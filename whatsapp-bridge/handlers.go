package main

import (
	"context"
	"log"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

func extractMessageText(msg *waE2E.Message) string {
	if msg == nil {
		return ""
	}
	if txt := msg.GetConversation(); txt != "" {
		return txt
	}
	if ext := msg.GetExtendedTextMessage(); ext != nil && ext.GetText() != "" {
		return ext.GetText()
	}
	if img := msg.GetImageMessage(); img != nil && img.GetCaption() != "" {
		return "[Image] " + img.GetCaption()
	}
	if vid := msg.GetVideoMessage(); vid != nil && vid.GetCaption() != "" {
		return "[Video] " + vid.GetCaption()
	}
	if doc := msg.GetDocumentMessage(); doc != nil && doc.GetCaption() != "" {
		return "[Document] " + doc.GetCaption()
	}
	return ""
}

func resolveDisplayName(ctx context.Context, client *whatsmeow.Client, jid types.JID, fallback string) string {
	if client != nil && client.Store != nil && client.Store.Contacts != nil && !jid.IsEmpty() {
		if info, err := client.Store.Contacts.GetContact(ctx, jid); err == nil && info.Found {
			if info.FullName != "" {
				return info.FullName
			}
			if info.PushName != "" {
				return info.PushName
			}
		}
	}
	if fallback != "" {
		return fallback
	}
	if jid.User != "" {
		return jid.User
	}
	return jid.String()
}

func isPhoneJID(jid types.JID) bool {
	return !jid.IsEmpty() && (jid.Server == types.DefaultUserServer || jid.Server == types.LegacyUserServer)
}

func isLIDJID(jid types.JID) bool {
	return !jid.IsEmpty() && (jid.Server == types.HiddenUserServer || jid.Server == types.HostedLIDServer)
}

func canonicalizeJID(ctx context.Context, client *whatsmeow.Client, jid types.JID, altJID types.JID) types.JID {
	if isLIDJID(jid) {
		if isPhoneJID(altJID) {
			return altJID.ToNonAD()
		}
		if client != nil && client.Store != nil && client.Store.LIDs != nil {
			if pn, err := client.Store.LIDs.GetPNForLID(ctx, jid.ToNonAD()); err == nil && !pn.IsEmpty() {
				return pn.ToNonAD()
			}
		}
	}
	return jid.ToNonAD()
}

func BackfillExistingLIDs(ctx context.Context, client *whatsmeow.Client, store *MessageStore) {
	if client == nil || client.Store == nil || client.Store.LIDs == nil || store == nil {
		return
	}
	lids, err := store.ListLIDChatJIDs()
	if err != nil || len(lids) == 0 {
		return
	}
	migrated := 0
	for _, rawLID := range lids {
		parsed, err := types.ParseJID(rawLID)
		if err != nil {
			continue
		}
		canonical := canonicalizeJID(ctx, client, parsed, types.EmptyJID)
		if isPhoneJID(canonical) && canonical.String() != rawLID {
			if err := store.MigrateLIDChatJID(rawLID, canonical.String()); err == nil {
				migrated++
			}
		}
	}
	if migrated > 0 {
		log.Printf("Migrated %d @lid WhatsApp chats/threads to canonical phone JIDs", migrated)
	}
}

func makeEventHandler(client *whatsmeow.Client, store *MessageStore) func(any) {
	return func(rawEvt any) {
		ctx := context.Background()
		switch evt := rawEvt.(type) {
		case *events.Connected:
			BackfillExistingLIDs(ctx, client, store)

		case *events.Message:
			text := extractMessageText(evt.Message)
			if text == "" {
				return
			}
			var chatAlt types.JID
			if !evt.Info.IsGroup {
				if evt.Info.IsFromMe {
					chatAlt = evt.Info.RecipientAlt
				} else {
					chatAlt = evt.Info.SenderAlt
				}
			}
			canonicalChat := canonicalizeJID(ctx, client, evt.Info.Chat, chatAlt)
			canonicalSender := canonicalizeJID(ctx, client, evt.Info.Sender, evt.Info.SenderAlt)
			chatJID := canonicalChat.String()
			ts := evt.Info.Timestamp.UTC().Format(time.RFC3339)

			senderName := "Me"
			if !evt.Info.IsFromMe {
				senderName = resolveDisplayName(ctx, client, canonicalSender, evt.Info.PushName)
			}
			chatName := resolveDisplayName(ctx, client, canonicalChat, evt.Info.PushName)

			if err := store.UpsertChat(chatJID, chatName, ts); err != nil {
				log.Printf("upsert chat %s error: %v", chatJID, err)
			}
			if err := store.UpsertMessage(evt.Info.ID, chatJID, senderName, text, ts, evt.Info.IsFromMe); err != nil {
				log.Printf("upsert message %s error: %v", evt.Info.ID, err)
			}

		case *events.HistorySync:
			if evt.Data == nil {
				return
			}
			for _, conv := range evt.Data.GetConversations() {
				chatJIDStr := conv.GetID()
				if chatJIDStr == "" {
					continue
				}
				parsedChatJID, _ := types.ParseJID(chatJIDStr)
				canonicalChat := parsedChatJID
				if !parsedChatJID.IsEmpty() {
					canonicalChat = canonicalizeJID(ctx, client, parsedChatJID, types.EmptyJID)
					chatJIDStr = canonicalChat.String()
				}
				chatName := conv.GetName()
				if chatName == "" && !canonicalChat.IsEmpty() {
					chatName = resolveDisplayName(ctx, client, canonicalChat, "")
				}

				latestTS := ""
				for _, histMsg := range conv.GetMessages() {
					webMsg := histMsg.GetMessage()
					if webMsg == nil || webMsg.GetKey() == nil {
						continue
					}
					text := extractMessageText(webMsg.GetMessage())
					if text == "" {
						continue
					}
					msgID := webMsg.GetKey().GetID()
					fromMe := webMsg.GetKey().GetFromMe()
					tsUnix := int64(webMsg.GetMessageTimestamp())
					ts := time.Unix(tsUnix, 0).UTC().Format(time.RFC3339)
					if ts > latestTS {
						latestTS = ts
					}

					sender := "Me"
					if !fromMe {
						sender = chatName
						if p := webMsg.GetKey().GetParticipant(); p != "" {
							if pJID, err := types.ParseJID(p); err == nil {
								sender = resolveDisplayName(ctx, client, canonicalizeJID(ctx, client, pJID, types.EmptyJID), "")
							}
						}
					}
					_ = store.UpsertMessage(msgID, chatJIDStr, sender, text, ts, fromMe)
				}
				if latestTS != "" || chatName != "" {
					_ = store.UpsertChat(chatJIDStr, chatName, latestTS)
				}
			}
			BackfillExistingLIDs(ctx, client, store)
		}
	}
}
