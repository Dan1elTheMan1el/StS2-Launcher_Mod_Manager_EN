#!/usr/bin/env python3
"""
notify_discord.py

Posts a Discord webhook message saying whether a translated release was
built and published, or at which stage it failed. Reads everything from
environment variables so the workflow never has to interpolate untrusted
release text (title/notes) directly into a shell command.

Required env vars:
    DISCORD_WEBHOOK_URL   Discord webhook URL (repo secret)
    RELEASE_URL           HTML URL of the translated GitHub release
    RELEASE_TAG           Tag of the translated release (e.g. v1.2.3-en)
    SOURCE_TAG            Tag of the original (untranslated) release
    TRANSLATE_RESULT      Result of the translate job
    BUILD_RESULT          Result of the build job
    RUN_URL               URL of the workflow run

Exits 0 even on failure to notify — a missing/broken webhook shouldn't
fail the whole workflow run, it just means you won't get pinged.
"""
import json
import os
import sys
import urllib.request
import urllib.error


def main() -> int:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not webhook_url:
        print("DISCORD_WEBHOOK_URL not set, skipping Discord notification.", file=sys.stderr)
        return 0

    release_url = os.environ.get("RELEASE_URL", "")
    release_tag = os.environ.get("RELEASE_TAG", "")
    source_tag = os.environ.get("SOURCE_TAG", "")

    translated = os.environ.get("TRANSLATE_RESULT", "")
    built = os.environ.get("BUILD_RESULT", "")
    run_url = os.environ.get("RUN_URL", "")

    if built == "success":
        content = f"**Released `{release_tag}`** with APK attached\n{release_url}"
    elif translated == "success" and built == "skipped":
        content = f"`{source_tag}`: nothing to translate, no release made\n{run_url}"
    else:
        stage = "build" if translated == "success" else "translation"
        content = f"**Release of `{source_tag}` failed** during {stage}\n{run_url}"

    body = json.dumps({"content": content}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; sts2-translate-bot/1.0)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        print("Discord notification sent.")
    except urllib.error.HTTPError as e:
        print(f"! Discord webhook failed: HTTP {e.code} {e.read().decode(errors='replace')}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"! Discord webhook failed: {e}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())