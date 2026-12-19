# Security notes

This service is designed for local use on a trusted Sprut.hub host.

- Keep the HTTP listener bound to `127.0.0.1`.
- Keep `/opt/camera-service/config.json` private; it contains camera credentials and a Telegram bot token.
- Do not commit the filled-in Sprut.hub scenario or RTSP URLs containing credentials.
- Rotate the Telegram bot token immediately if it is exposed.
- Do not expose port `8899` to the LAN or the public Internet.

Please do not report secrets in public issues. Redact credentials, tokens, private URLs, and public IPs from logs before sharing them.
