package main

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"
	"unicode"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

type sendRequest struct {
	Recipient string `json:"recipient"`
	Message   string `json:"message"`
}

type sendResponse struct {
	Success   bool   `json:"success"`
	MessageID string `json:"message_id,omitempty"`
	Timestamp string `json:"timestamp,omitempty"`
	Error     string `json:"error,omitempty"`
}

type statusResponse struct {
	Online    bool   `json:"online"`
	Connected bool   `json:"connected"`
	JID       string `json:"jid,omitempty"`
}

func writeJSON(w http.ResponseWriter, statusCode int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(statusCode)
	_ = json.NewEncoder(w).Encode(v)
}

func parseRecipientJID(raw string) (types.JID, error) {
	cleaned := strings.TrimSpace(raw)
	if cleaned == "" {
		return types.EmptyJID, errors.New("recipient is required")
	}
	if strings.Contains(cleaned, "@") {
		jid, err := types.ParseJID(cleaned)
		if err != nil || jid.User == "" {
			return types.EmptyJID, errors.New("invalid whatsapp JID")
		}
		return jid.ToNonAD(), nil
	}

	var digits strings.Builder
	for _, r := range cleaned {
		if unicode.IsDigit(r) {
			digits.WriteRune(r)
		}
	}
	phoneDigits := digits.String()
	if len(phoneDigits) < 7 || len(phoneDigits) > 15 {
		return types.EmptyJID, errors.New("invalid phone number")
	}
	return types.NewJID(phoneDigits, types.DefaultUserServer), nil
}

func newHTTPMux(client *whatsmeow.Client, store *MessageStore) http.Handler {
	mux := http.NewServeMux()

	mux.HandleFunc("/api/status", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, statusResponse{Online: true})
			return
		}
		connected := client != nil && client.IsConnected() && client.IsLoggedIn()
		jidStr := ""
		if client != nil && client.Store != nil && client.Store.ID != nil {
			jidStr = client.Store.ID.String()
		}
		writeJSON(w, http.StatusOK, statusResponse{
			Online:    true,
			Connected: connected,
			JID:       jidStr,
		})
	})

	mux.HandleFunc("/api/send", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, sendResponse{Success: false, Error: "method not allowed"})
			return
		}
		if client == nil || !client.IsConnected() || !client.IsLoggedIn() {
			writeJSON(w, http.StatusServiceUnavailable, sendResponse{
				Success: false,
				Error:   "WhatsApp bridge is not connected or QR-paired yet",
			})
			return
		}

		var req sendRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, sendResponse{Success: false, Error: "invalid JSON body"})
			return
		}
		msgText := strings.TrimSpace(req.Message)
		if msgText == "" {
			writeJSON(w, http.StatusBadRequest, sendResponse{Success: false, Error: "message cannot be empty"})
			return
		}

		targetJID, err := parseRecipientJID(req.Recipient)
		if err != nil {
			writeJSON(w, http.StatusBadRequest, sendResponse{Success: false, Error: err.Error()})
			return
		}

		resp, err := client.SendMessage(r.Context(), targetJID, &waE2E.Message{
			Conversation: proto.String(msgText),
		})
		if err != nil {
			writeJSON(w, http.StatusBadGateway, sendResponse{Success: false, Error: err.Error()})
			return
		}

		ts := resp.Timestamp.UTC().Format(time.RFC3339)
		chatJID := targetJID.String()
		chatName := resolveDisplayName(r.Context(), client, targetJID, "")
		_ = store.UpsertChat(chatJID, chatName, ts)
		_ = store.UpsertMessage(resp.ID, chatJID, "Me", msgText, ts, true)

		writeJSON(w, http.StatusOK, sendResponse{
			Success:   true,
			MessageID: resp.ID,
			Timestamp: ts,
		})
	})

	return mux
}
