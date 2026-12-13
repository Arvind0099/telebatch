# Security

Please report vulnerabilities privately through GitHub: *Security → Report a
vulnerability*. Do not open a public issue.

If a token or password was ever committed or pasted somewhere, treat it as lost: revoke
the bot token at @BotFather, change the MongoDB password and `ADMIN_PASSWORD`.

An API key (`tbk_…`) that leaked: delete it on the dashboard (*System → API access*);
the next request with it is refused. Make a new one for the program. Batches the old
key sent keep running, so cancel them there if they are not yours. Keys are stored only
as a SHA-256 fingerprint and are never part of a backup.
