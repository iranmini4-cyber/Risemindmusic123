"""Create a Pyrogram StringSession for the cloud voice-chat companion.

Run this locally once. Do not commit the generated string or paste it into chat.
Store it only as the STRING_SESSION secret in your hosting provider.
"""
import asyncio
from getpass import getpass

from pyrogram import Client


async def main():
    raw_api_id = input("Telegram API_ID (from my.telegram.org): ").strip()
    if not raw_api_id.isdigit():
        raise SystemExit("API_ID must be numeric.")
    api_hash = getpass("Telegram API_HASH (hidden input): ").strip()
    if not api_hash:
        raise SystemExit("API_HASH is required.")

    print(
        "\\nIMPORTANT: The next login prompt must use the Telegram account "
        "that will actually play music in groups.\\n"
        "The account that created API_ID/API_HASH can be different and does "
        "not need to join any group.\\n"
        "Do NOT enter the developer-only account if it must never join groups.\\n"
    )

    async with Client(
        "nava_session_generator",
        api_id=int(raw_api_id),
        api_hash=api_hash,
        in_memory=True,
    ) as app:
        account = await app.get_me()
        session_string = await app.export_session_string()

    display_name = " ".join(
        part for part in (account.first_name, account.last_name) if part
    ) or "Telegram account"
    print("\nAuthorised account:", display_name)
    print("Copy the full line below into Railway as STRING_SESSION.")
    print("Treat it like your Telegram password. Do not send it to anyone.\n")
    print(session_string)


if __name__ == "__main__":
    asyncio.run(main())
