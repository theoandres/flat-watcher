# 🏠 Flat watcher · Brno

Checks **8 Brno rental portals every ~10 minutes** (Sreality, Bezrealitky, iDNES Reality,
Bazoš, UlovDomov, Reality Brno, RealityMIX, Eurobydlení) and:

- 📱 **sends you an alert** the moment a flat that matches your wishes appears: photo, price
  with fees, district, and how long the tram/bus ride is to the places you care about
- 🗺️ keeps a **live dashboard** with every matching flat on a list and a map, with filters

It runs by itself on GitHub's servers. Nothing to install, nothing to keep running at home.

---

## Getting started (about 5 minutes)

### 1. Open the dashboard

**👉 https://theoandres.github.io/flat-watcher/** (bookmark it, it works on the phone too)

You'll see everything currently on offer in Brno with the starting settings. Play with the
filters at the top. They're only on your screen and change nothing for the alerts.

### 2. Get alerts on your phone

Alerts go through **ntfy**, a free notification app that needs no account.

1. Install **ntfy** ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy) ·
   [iPhone](https://apps.apple.com/app/ntfy/id1625396347)).
2. Tap **+** (Subscribe to topic) and type the **topic name Theo sent you** (a long random
   name; treat it like a password, anyone who knows it can read your alerts).
   Leave the server as `ntfy.sh`.
3. Done. You'll see a "Flat watcher is running" message, and from now on one notification per
   new flat. Tapping it opens the listing.

> Want to check it works? Go to the **Actions** tab → **Send a test alert** → **Run workflow**.

<details>
<summary>Prefer Discord (or Telegram) instead?</summary>

**Discord:** in your server, *Server settings → Integrations → Webhooks → New webhook*, pick a
channel, **Copy webhook URL** and send it to Theo. He adds it as the `DISCORD_WEBHOOK` secret.
Alerts then come as nice cards with the photo.

**Telegram:** needs a bot (via @BotFather) and the chat ID; ask Theo, it's a few more steps.

You can use several at once. Each one you set up gets every alert.
</details>

### 3. Tell it what you're looking for

All settings are in one file: **[`config.toml`](config.toml)**.

1. Open it and click the ✏️ **pencil** (top right of the file).
2. Change the numbers or lists. Every setting has a comment explaining it.
3. Click **Commit changes…** → **Commit changes**.

Within a few minutes the watcher runs with the new settings. It **won't flood you**: whatever
matches at that moment is shown on the dashboard and counted as already seen, you get one
short "new settings" message, and after that only genuinely new flats.

**The most useful settings:**

| I want… | Change this |
|---|---|
| a different budget (higher or lower) | `max_rent` and `max_total` (rent + fees), `min_rent` for the cheapest |
| a bigger flat | `min_area = 50` |
| 2 or 3 rooms only | `min_rooms = 2`, `max_rooms = 3` |
| only some parts of Brno | `districts = ["Brno-střed", "Brno-Královo Pole"]` (names below) |
| commute times to my work | add a `[[location.places]]` block with its coordinates |
| only flats ≤ 30 min from work | `max_minutes = 30` in that place's block |
| only furnished flats | `furniture = ["furnished", "partly furnished"]` |
| only empty (unfurnished) flats | `furniture = ["unfurnished"]` |
| no flats without a lift | `skip_labels = ["no lift"]` |
| only flats where pets are OK | `require_labels = ["pets OK"]` |
| nothing in a basement | `skip_words = ["suterén"]` |
| only flats free by March | `available_by = "2027-03-01"` |

**Two kinds of settings:** `[price]`, `[flat]` and `districts` decide what's shown at all.
`[filters]` and `max_minutes` only decide what you get **alerts** about. Flats that fail those
still appear on the dashboard when you untick *"Matches my alert settings"*, so you can
always check what you're missing.

If you make a typo, the run fails (red ❌ in the **Actions** tab) and the error message says
which line is wrong. Fix the file and it carries on.

---

## Questions

**How fast are alerts?** GitHub starts the check every 10 minutes, sometimes a few minutes
late. Expect most flats within 10-20 minutes of being listed.

**Why didn't I get an alert for a flat I see on the dashboard?** Either it was already on the
market when the watcher started or when you last changed settings (shown as *"listed before
watching started"*), or it fails one of your `[filters]`. The card then says 🔕 why.

**Fees ("zálohy").** Many listings don't state utilities. Those are still shown and alerted
(marked *fees not stated*). Better one alert too many than a missed flat.

**"maybe the same flat as on …"** The same flat is often listed on several portals. The
dashboard merges them into one card ("also on …"), and alerts mention a likely duplicate.

**"Portal X is down" message.** A portal changed its website or is blocking the watcher. The
others keep working. You'll get a "working again" message when it recovers.

**Daily message at 21:00.** A short "still running, N new today", so silence never means it
quietly stopped. Turn it off with `daily_summary_at = ""`.

**Pausing it.** *Actions → Check for new flats → ⋯ → Disable workflow* (and *Enable* later).

**Found a flat? 🎉** Disable the workflow as above. Nothing else to clean up.

---

## Brno district names (for `districts`)

Copy them exactly, including the `Brno-` prefix and accents.

| Centre | North | East | South | West |
|---|---|---|---|---|
| Brno-střed | Brno-Královo Pole | Brno-Židenice | Brno-jih | Brno-Žabovřesky |
| | Brno-sever | Brno-Vinohrady | Brno-Tuřany | Brno-Komín |
| | Brno-Řečkovice a Mokrá Hora | Brno-Líšeň | Brno-Chrlice | Brno-Bystrc |
| | Brno-Medlánky | Brno-Maloměřice a Obřany | | Brno-Kníničky |
| | Brno-Ivanovice | Brno-Slatina | | Brno-Jundrov |
| | Brno-Jehnice | Brno-Černovice | | Brno-Žebětín |
| | Brno-Ořešín | | | Brno-Kohoutovice |
| | Brno-Útěchov | | | Brno-Bosonohy |
| | | | | Brno-Bohunice |
| | | | | Brno-Starý Lískovec |
| | | | | Brno-Nový Lískovec |

The district is decided by the flat's actual position on the map inside the official
OpenStreetMap boundary, not by what the listing claims.

---

<details>
<summary>How it works (for the curious)</summary>

- `flats/watcher.py`: one run = read all portals → compare with what it has seen → alert new
  matches → write `site/data.json`. Python standard library only.
- `flats/transit.py`: from the open IDS JMK timetable (GTFS), precomputes the door-to-door
  public transport time from every stop to your places (backward connection scan, verified
  against IDOS to within 1-2 minutes). Recomputed weekly and whenever places change.
- `flats/districts.py`: the 29 Brno district boundaries.
- `dashboard/index.html`: the dashboard (one plain HTML file, same look as Theo's homelab), published to GitHub Pages.
- The watcher's memory (which flats it has seen) lives in the `state` branch. Delete that
  branch to start completely from scratch.
- `.github/workflows/watch.yml` runs it every 10 minutes; `test-alert.yml` sends a test message.

Locally: `python3 flats/transit.py && python3 flats/watcher.py --dry-run`
</details>
