---
"comicarr": patch
---

When many comics are imported at once, all of their messages now arrive. Telegram, Discord, Slack, Matrix and others refuse messages that come too fast and say how long to wait. Comicarr threw those messages away, so of 60 at once only 14 to 30 arrived. It now waits as long as the service asks, up to two minutes for a message, and sends again in the same order. Imports do not wait for this. A message to a service that is down for a moment is also sent again. If Comicarr stops meanwhile, the waiting messages go out after the next start. Slack, Mattermost and Gotify no longer log "notifications sent" after a failure.
