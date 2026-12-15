"""
Standalone WhatsApp MCP Server for Rufus.
Can be executed as a standard MCP server via stdio by any MCP-compliant client.
Credits: Adapted from Luke Harries (lharries/whatsapp-mcp, MIT License).
"""
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.whatsapp.tools import (
    get_whatsapp_status,
    save_contact_number,
    whatsapp_get_last_interaction,
    whatsapp_get_message_context,
    whatsapp_list_chats,
    whatsapp_list_messages,
    whatsapp_search_contacts,
    whatsapp_send_message,
)

mcp = FastMCP("whatsapp-mcp")


@mcp.tool()
def search_contacts(
    query: Annotated[str, Field(description="The name or phone number to search for")],
) -> str:
    """Searches for contacts in WhatsApp by name or phone number."""
    return whatsapp_search_contacts(query)


@mcp.tool()
def list_messages(
    chat: Annotated[str, Field(description="Optional contact name, phone number, or chat JID to filter by")] = "",
    limit: Annotated[int, Field(description="Number of recent messages to fetch (default 5)")] = 5,
    query: Annotated[str, Field(description="Optional search term to search within messages")] = "",
) -> str:
    """Retrieves recent messages from WhatsApp or searches messages for a keyword."""
    return whatsapp_list_messages(chat=chat, limit=limit, query=query)


@mcp.tool()
def send_message(
    recipient: Annotated[
        str,
        Field(description="The exact contact name (e.g. 'Ansh Mhjn') or real phone number specified by the user. Do not invent numbers."),
    ],
    message: Annotated[str, Field(description="The message text to send")],
) -> str:
    """Sends or drafts a WhatsApp message. Pass the exact contact name or phone number as spoken by the user. NEVER invent, hallucinate, or substitute fake phone numbers."""
    return whatsapp_send_message(recipient=recipient, message=message)


@mcp.tool()
def get_last_interaction(
    contact: Annotated[str, Field(description="The name or phone number of the contact to check replies from")],
) -> str:
    """Finds the latest reply or message exchanged with a specific WhatsApp contact. Use when the user asks 'what did they reply?', 'did [name] respond?', or wants to check replies from a contact."""
    return whatsapp_get_last_interaction(contact)


@mcp.tool()
def list_chats(
    limit: Annotated[int, Field(description="Maximum number of chats to list (default 10)")] = 10,
    query: Annotated[str, Field(description="Optional name or JID filter")] = "",
) -> str:
    """Lists recent WhatsApp conversations ordered by last activity timestamp, optionally filtered by contact or chat name."""
    return whatsapp_list_chats(limit=limit, query=query)


@mcp.tool()
def get_message_context(
    message_id: Annotated[str, Field(description="The target WhatsApp message ID")],
    before: Annotated[int, Field(description="Number of preceding messages to include (default 3)")] = 3,
    after: Annotated[int, Field(description="Number of following messages to include (default 3)")] = 3,
) -> str:
    """Retrieves WhatsApp messages immediately before and after a specific message ID for conversation context."""
    return whatsapp_get_message_context(message_id=message_id, before=before, after=after)


@mcp.tool()
def save_contact(
    name: Annotated[str, Field(description="The person's contact name (e.g. 'Ansh Mhjn' or 'Mom')")],
    phone: Annotated[str, Field(description="Their real phone number including country code (e.g. '+910000000000')")],
    notes: Annotated[str, Field(description="Optional context or relationship note (e.g. 'close friend', 'work')")] = "",
) -> str:
    """Saves a contact's name, real phone number, and optional notes into Rufus's WhatsApp SQLite address book."""
    return save_contact_number(name=name, phone=phone, notes=notes)


@mcp.tool()
def get_status() -> dict:
    """Check connectivity to WhatsApp bridge and database."""
    return get_whatsapp_status()


if __name__ == "__main__":
    mcp.run()

