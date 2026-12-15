package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/mdp/qrterminal/v3"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
	waLog "go.mau.fi/whatsmeow/util/log"
)

func getenvDefault(key, fallback string) string {
	if val := os.Getenv(key); val != "" {
		return val
	}
	return fallback
}

func main() {
	addr := getenvDefault("WHATSAPP_BRIDGE_ADDR", "127.0.0.1:8080")
	dataDBPath := getenvDefault("WHATSAPP_DATA_DB", filepath.Join("..", "data", "whatsapp.db"))
	sessionDBPath := getenvDefault("WHATSAPP_SESSION_DB", filepath.Join("store", "session.db"))

	absSessionDB, err := filepath.Abs(sessionDBPath)
	if err != nil {
		log.Fatalf("Failed to resolve session DB path: %v", err)
	}
	if err := os.MkdirAll(filepath.Dir(absSessionDB), 0o755); err != nil {
		log.Fatalf("Failed to create session store directory: %v", err)
	}

	msgStore, err := OpenMessageStore(dataDBPath)
	if err != nil {
		log.Fatalf("Failed to open shared WhatsApp DB: %v", err)
	}
	defer msgStore.Close()

	ctx := context.Background()
	sessionDSN := fmt.Sprintf("file:%s?_pragma=foreign_keys(1)&_pragma=journal_mode(WAL)&_pragma=busy_timeout(5000)", filepath.ToSlash(absSessionDB))
	container, err := sqlstore.New(ctx, "sqlite", sessionDSN, waLog.Stdout("Database", "WARN", true))
	if err != nil {
		log.Fatalf("Failed to open whatsmeow session store: %v", err)
	}

	deviceStore, err := container.GetFirstDevice(ctx)
	if err != nil {
		log.Fatalf("Failed to load device store: %v", err)
	}

	client := whatsmeow.NewClient(deviceStore, waLog.Stdout("Client", "WARN", true))
	client.AddEventHandler(makeEventHandler(client, msgStore))

	httpSrv := &http.Server{
		Addr:              addr,
		Handler:           newHTTPMux(client, msgStore),
		ReadHeaderTimeout: 5 * time.Second,
	}
	go func() {
		log.Printf("WhatsApp bridge HTTP API listening on http://%s", addr)
		if err := httpSrv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Fatalf("HTTP server error: %v", err)
		}
	}()

	if client.Store.ID == nil {
		qrChan, err := client.GetQRChannel(ctx)
		if err != nil {
			log.Fatalf("Failed to get QR channel: %v", err)
		}
		if err := client.Connect(); err != nil {
			log.Fatalf("Failed to connect to WhatsApp: %v", err)
		}
		go func() {
			for evt := range qrChan {
				if evt.Event == "code" {
					fmt.Println("\nScan this QR code in WhatsApp -> Linked Devices -> Link a Device:")
					qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, os.Stdout)
				} else {
					log.Printf("WhatsApp QR login event: %s", evt.Event)
				}
			}
		}()
	} else {
		if err := client.Connect(); err != nil {
			log.Fatalf("Failed to reconnect saved WhatsApp session: %v", err)
		}
		log.Printf("Reconnected WhatsApp session (%s)", client.Store.ID.String())
		BackfillExistingLIDs(ctx, client, msgStore)
	}

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, os.Interrupt, syscall.SIGTERM)
	<-stop

	log.Println("Shutting down WhatsApp bridge...")
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = httpSrv.Shutdown(shutdownCtx)
	client.Disconnect()
}
