package main

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"

	_ "modernc.org/sqlite"
)

type MessageStore struct {
	db *sql.DB
}

func OpenMessageStore(dbPath string) (*MessageStore, error) {
	absPath, err := filepath.Abs(dbPath)
	if err != nil {
		return nil, fmt.Errorf("resolve db path: %w", err)
	}
	if err := os.MkdirAll(filepath.Dir(absPath), 0o755); err != nil {
		return nil, fmt.Errorf("create db dir: %w", err)
	}

	dsn := fmt.Sprintf("file:%s?_pragma=journal_mode(WAL)&_pragma=busy_timeout(5000)&_pragma=synchronous(NORMAL)", filepath.ToSlash(absPath))
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, fmt.Errorf("open sqlite: %w", err)
	}

	// Single writer connection prevents internal Go goroutine SQLITE_BUSY contention.
	db.SetMaxOpenConns(1)

	if _, err := db.Exec("PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;"); err != nil {
		db.Close()
		return nil, fmt.Errorf("set pragmas: %w", err)
	}

	schema := `
	CREATE TABLE IF NOT EXISTS chats (
		jid TEXT PRIMARY KEY,
		name TEXT,
		last_message_time TEXT
	);
	CREATE TABLE IF NOT EXISTS messages (
		id TEXT PRIMARY KEY,
		chat_jid TEXT,
		sender TEXT,
		content TEXT,
		timestamp TEXT,
		is_from_me INTEGER
	);
	CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_jid, timestamp);
	`
	if _, err := db.Exec(schema); err != nil {
		db.Close()
		return nil, fmt.Errorf("init schema: %w", err)
	}

	return &MessageStore{db: db}, nil
}

func (s *MessageStore) Close() error {
	if s == nil || s.db == nil {
		return nil
	}
	return s.db.Close()
}

func (s *MessageStore) UpsertChat(jid, name, lastMessageTime string) error {
	if jid == "" {
		return nil
	}
	_, err := s.db.Exec(
		`INSERT INTO chats (jid, name, last_message_time)
		 VALUES (?, ?, ?)
		 ON CONFLICT(jid) DO UPDATE SET
			name = CASE WHEN excluded.name != '' THEN excluded.name ELSE chats.name END,
			last_message_time = CASE
				WHEN chats.last_message_time IS NULL OR excluded.last_message_time > chats.last_message_time
				THEN excluded.last_message_time
				ELSE chats.last_message_time
			END`,
		jid, name, lastMessageTime,
	)
	return err
}

func (s *MessageStore) UpsertMessage(id, chatJID, sender, content, timestamp string, isFromMe bool) error {
	if id == "" || chatJID == "" {
		return nil
	}
	fromMeInt := 0
	if isFromMe {
		fromMeInt = 1
	}
	_, err := s.db.Exec(
		`INSERT INTO messages (id, chat_jid, sender, content, timestamp, is_from_me)
		 VALUES (?, ?, ?, ?, ?, ?)
		 ON CONFLICT(id) DO UPDATE SET
			sender = CASE WHEN excluded.sender != '' THEN excluded.sender ELSE messages.sender END,
			content = CASE WHEN excluded.content != '' THEN excluded.content ELSE messages.content END,
			timestamp = excluded.timestamp`,
		id, chatJID, sender, content, timestamp, fromMeInt,
	)
	return err
}

func (s *MessageStore) ListLIDChatJIDs() ([]string, error) {
	rows, err := s.db.Query(
		`SELECT DISTINCT jid FROM (
			SELECT jid FROM chats WHERE jid LIKE '%@lid' OR jid LIKE '%@hosted.lid'
			UNION
			SELECT chat_jid AS jid FROM messages WHERE chat_jid LIKE '%@lid' OR chat_jid LIKE '%@hosted.lid'
		)`,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var out []string
	for rows.Next() {
		var jid string
		if err := rows.Scan(&jid); err == nil && jid != "" {
			out = append(out, jid)
		}
	}
	return out, rows.Err()
}

func (s *MessageStore) MigrateLIDChatJID(lidJID, canonicalJID string) error {
	if lidJID == "" || canonicalJID == "" || lidJID == canonicalJID {
		return nil
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()

	if _, err := tx.Exec(`UPDATE messages SET chat_jid = ? WHERE chat_jid = ?`, canonicalJID, lidJID); err != nil {
		return err
	}
	if _, err := tx.Exec(
		`INSERT INTO chats (jid, name, last_message_time)
		 SELECT ?, name, last_message_time FROM chats WHERE jid = ?
		 ON CONFLICT(jid) DO UPDATE SET
			name = CASE WHEN chats.name IS NULL OR chats.name = '' THEN excluded.name ELSE chats.name END,
			last_message_time = CASE
				WHEN chats.last_message_time IS NULL OR (excluded.last_message_time IS NOT NULL AND excluded.last_message_time > chats.last_message_time)
				THEN excluded.last_message_time
				ELSE chats.last_message_time
			END`,
		canonicalJID, lidJID,
	); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM chats WHERE jid = ?`, lidJID); err != nil {
		return err
	}
	return tx.Commit()
}
