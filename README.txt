FS TEAM ZIP TO WEBSITE BOT

Railway setup:
1. Upload these files to a GitHub repository and deploy it on Railway.
2. Add Variables:
   BOT_TOKEN = your Telegram bot token
   ADMIN_ID = your numeric Telegram user ID (optional but recommended)
   DATA_DIR = /data
3. Add a Railway Volume and mount it at /data.
4. In Railway Settings > Networking, generate a public domain.
5. Deploy/redeploy. The same domain serves the bot health page and hosted sites.

Usage:
- Send a .zip file to the bot.
- Send a website name when asked.
- The bot replies with https://YOUR-RAILWAY-DOMAIN/sites/site-name/

ZIP requirements:
- index.html must be at the ZIP root (not inside another folder).
- Maximum ZIP upload: 19 MB.
- Maximum extracted size: 80 MB, maximum 300 files.
- Static HTML/CSS/JS/images only. This does not run PHP, Python, Node server apps, or databases.

Commands:
/start
/mysites
/delete website-slug
/cancel
/stats (admin only)

Important:
Only host files you own or have permission to publish. A hosted HTML page can contain
JavaScript; malicious or deceptive pages can harm visitors. Review ZIP contents before
publishing. This starter uses a shared domain, so do not host untrusted uploads.
