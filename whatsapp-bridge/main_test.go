package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"

	"go.mau.fi/whatsmeow/store/sqlstore"
)

func TestOpenMessageStoreAndUpsert(t *testing.T) {
	dbFile := filepath.Join(t.TempDir(), "whatsapp.db")
	store, err := OpenMessageStore(dbFile)
	if err != nil {
		t.Fatalf("OpenMessageStore failed: %v", err)
	}
	defer store.Close()

	if err := store.UpsertChat("919876543210@s.whatsapp.net", "Ansh", "2026-12-15T09:00:00Z"); err != nil {
		t.Fatalf("UpsertChat failed: %v", err)
	}
	if err := store.UpsertMessage("msg-1", "919876543210@s.whatsapp.net", "Ansh", "Hello Rufus", "2026-12-15T09:00:00Z", false); err != nil {
		t.Fatalf("UpsertMessage failed: %v", err)
	}

	var count int
	if err := store.db.QueryRow("SELECT count(*) FROM messages WHERE id = 'msg-1'").Scan(&count); err != nil {
		t.Fatalf("query failed: %v", err)
	}
	if count != 1 {
		t.Fatalf("expected 1 message, got %d", count)
	}
}

func TestParseRecipientJID(t *testing.T) {
	jid, err := parseRecipientJID("+91 98765-43210")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if jid.String() != "919876543210@s.whatsapp.net" {
		t.Fatalf("unexpected JID: %s", jid.String())
	}

	if _, err := parseRecipientJID("123"); err == nil {
		t.Fatalf("expected error for short phone number")
	}
}

func TestHTTPMuxStatusAndDisconnectedSend(t *testing.T) {
	mux := newHTTPMux(nil, nil)

	reqStatus := httptest.NewRequest(http.MethodGet, "/api/status", nil)
	recStatus := httptest.NewRecorder()
	mux.ServeHTTP(recStatus, reqStatus)
	if recStatus.Code != http.StatusOK {
		t.Fatalf("expected 200 on status, got %d", recStatus.Code)
	}
	var st statusResponse
	if err := json.Unmarshal(recStatus.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode status failed: %v", err)
	}
	if !st.Online || st.Connected {
		t.Fatalf("unexpected status: %+v", st)
	}

	reqSend := httptest.NewRequest(http.MethodPost, "/api/send", bytes.NewBufferString(`{"recipient":"+919876543210","message":"hi"}`))
	recSend := httptest.NewRecorder()
	mux.ServeHTTP(recSend, reqSend)
	if recSend.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 when disconnected, got %d", recSend.Code)
	}
}

func TestWhatsmeowSQLStoreInitializesWithPureGoSQLite(t *testing.T) {
	sessionDB := filepath.Join(t.TempDir(), "session.db")
	dsn := fmt.Sprintf("file:%s?_pragma=foreign_keys(1)&_pragma=journal_mode(WAL)&_pragma=busy_timeout(5000)", filepath.ToSlash(sessionDB))
	container, err := sqlstore.New(context.Background(), "sqlite", dsn, nil)
	if err != nil {
		t.Fatalf("sqlstore.New failed: %v", err)
	}
	defer container.Close()

	device, err := container.GetFirstDevice(context.Background())
	if err != nil {
		t.Fatalf("GetFirstDevice failed: %v", err)
	}
	if device == nil {
		t.Fatal("expected non-nil device")
	}
}

func TestMigrateLIDChatJID(t *testing.T) {
	dbFile := filepath.Join(t.TempDir(), "whatsapp.db")
	store, err := OpenMessageStore(dbFile)
	if err != nil {
		t.Fatalf("OpenMessageStore failed: %v", err)
	}
	defer store.Close()

	lidJID := "193793907269692@lid"
	phoneJID := "917719597855@s.whatsapp.net"
	if err := store.UpsertChat(lidJID, "Ajay Preet Singh", "2026-12-15T04:10:16Z"); err != nil {
		t.Fatalf("UpsertChat failed: %v", err)
	}
	if err := store.UpsertMessage("m1", lidJID, "Ajay Preet Singh", "Ok bro take care", "2026-12-15T04:10:16Z", false); err != nil {
		t.Fatalf("UpsertMessage failed: %v", err)
	}

	if err := store.MigrateLIDChatJID(lidJID, phoneJID); err != nil {
		t.Fatalf("MigrateLIDChatJID failed: %v", err)
	}

	lids, err := store.ListLIDChatJIDs()
	if err != nil {
		t.Fatalf("ListLIDChatJIDs failed: %v", err)
	}
	if len(lids) != 0 {
		t.Fatalf("expected 0 remaining @lid rows, got %v", lids)
	}

	var gotJID string
	if err := store.db.QueryRow("SELECT chat_jid FROM messages WHERE id = 'm1'").Scan(&gotJID); err != nil {
		t.Fatalf("query migrated message failed: %v", err)
	}
	if gotJID != phoneJID {
		t.Fatalf("expected %s, got %s", phoneJID, gotJID)
	}
}

