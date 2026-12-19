# Browser relay

Since December 2026, InfoFer's itinerary search (`/ro-RO/Trains/TrainsResult`)
only answers after a Cloudflare Turnstile check that runs in the visitor's
browser. A plain HTTP client gets `ReCaptchaFailed`. The relay lets the API
use an ordinary desktop Chrome for those lookups instead: the browser loads
the train's page as any visitor would, the site runs its own check and search,
and the extension hands the site's response back unchanged. Nothing is
disguised or automated beyond opening the page.

```
API container --(127.0.0.1:8122, pasta -T)--> host --(SSH tunnel)--> relay host
                                                       server.py on 127.0.0.1:8121
                                                       ^  GET /next, POST /result
                                                       Chrome + extension/
```

* `server.py` (standard library only) holds a small queue. `POST /fetch`
  waits until the browser has answered, up to `RELAY_WAIT` seconds. Two
  callers asking for the same train and day share one page load.
* `extension/` long-polls `GET /next`, opens
  `/ro-RO/Train/<number>?Date=DD.MM.YYYY` in a tab of its own window, and
  captures the page's own `TrainsResult` response via a jQuery
  `ajaxComplete` hook (`capture.js`, which runs in the page). It reports
  `challenge` if a visible check needs a person, and never lets the page
  reload itself more than once.
* Every request needs `X-Relay-Token`. The server listens on loopback only.

The API polls a watched train every `WATCH_SECONDS` (300), and only from 45
minutes before departure to 30 minutes after arrival, so the browser loads a
page every five minutes per watched train at most.

## Setup

On the machine with the desktop Chrome:

```sh
mkdir -p ~/intarzieri-relay ~/.config/intarzieri-relay
cp -r server.py extension ~/intarzieri-relay/
umask 077
printf 'RELAY_TOKEN=%s\n' "$(openssl rand -hex 32)" > ~/.config/intarzieri-relay/env
cp ~/intarzieri-relay/extension/config.example.js ~/intarzieri-relay/extension/config.js
# put the same token in config.js
```

Run `server.py` as a user service with `EnvironmentFile` pointing at that env
file. Then, in Chrome, go to `chrome://extensions`, turn on Developer mode,
and choose **Load unpacked** → `~/intarzieri-relay/extension`. After you
change `background.js`, bump the version and press ↻ on that page. Don't
restart Chrome: other tabs may lose their sessions.

On the API host, keep an SSH tunnel up as a user service
(`ssh -N -L 127.0.0.1:8122:127.0.0.1:8121 <relay-host>`, `Restart=always`).
Put `RELAY_URL=http://127.0.0.1:8122` in `site.env` and
`RELAY_TOKEN=<same token>` in `~/.config/train-api/relay.env`, then run
`./deploy.sh --api`.

`GET /health` on the relay shows how long ago the extension last asked for
work, and how many lookups it has served and failed.

## Alerts

With `NTFY_TOPIC` set, the API checks the relay's `/health` every
`RELAY_CHECK_SECONDS` (120). After two bad checks in a row it sends one ntfy
alert, and it sends one more on recovery. A check is bad when the relay or
the tunnel does not answer, or when the extension has not asked for work for
`RELAY_STALE_SECONDS` (150), for example because Chrome is closed. A
lookup that ends with a visible Cloudflare check that needs a click sends its
own alert, which clears after the next successful lookup.
