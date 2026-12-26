# Scheduling, templates and campaigns

- [Set up the scheduler](#set-up-the-scheduler)
- [Send one newsletter later](#send-one-newsletter-later)
- [Templates](#templates)
- [Campaigns](#campaigns)
- [People who join late](#people-who-join-late)
- [Pausing and editing](#pausing-and-editing)
- [Alerts](#alerts)
- [When something goes wrong](#when-something-goes-wrong)

---

## Set up the scheduler

**Why it's needed.** A website only does something when somebody visits it. To send an email at
9:00 with nobody there, the server itself has to start a command: `send_scheduled`. A *cron job*
is one line that tells the server to run a command at set times.

- **Once per site.** One job covers every scheduled newsletter and every campaign, now and
  later. Creating a campaign never adds or changes a job.
- **The plugin doesn't add it by itself.** Until you set it up, sending right away works, but
  nothing scheduled goes out.
- **It runs every 5 minutes.** It sends whatever is due and otherwise does nothing, so a 9:00
  email leaves between 9:00 and 9:05. Overlapping runs are harmless.

Which way to set it up depends on where the site runs:

| Your site runs on | Do this |
|---|---|
| Your own server or VPS | [`setup_cron`](#your-own-server-or-vps), or [add the line by hand](#adding-the-line-by-hand) |
| Docker | [A second container, or the server's cron](#docker) |
| Heroku, Render, Railway or similar | [The platform's own scheduler](#managed-platforms) |
| Not sure | If you can log in with SSH and `crontab -l` is a known command, use the first row. Otherwise ask your host how to "run a command every 5 minutes". |

### Your own server or VPS

Log in **as the user the site runs as**, activate the site's virtual environment, and run this in
the folder with `manage.py`:

```bash
python manage.py setup_cron
```

It first tries the job the way cron will start it, without sending anything, then adds it and
tells you which database and delivery mode it uses. Your other cron jobs are left alone, and
running it again is safe.

| Command | What it does |
|---|---|
| `setup_cron` | Add the job. |
| `setup_cron --status` | Show the job and when it last ran. |
| `setup_cron --print` | Only show the line, to add yourself. |
| `setup_cron --remove` | Take it out again. Scheduled emails stop. |

**If it says the job fails or gets different settings:** cron doesn't see environment variables
that are set in your shell or in the site's service. If they are in a file, name it:

```bash
python manage.py setup_cron --env-file /path/to/site.env
```

The file is read by the shell, so it needs `NAME=value` lines, with quotes around values that
contain spaces. Secrets stay in that file; they are never written into the cron job.

**Several sites on one server:** run it once in each site's folder. **Moving a site:** run
`--remove` in the old place first, then `setup_cron` in the new one. **If each release gets its
own folder,** run it from the link that always points at the live one (such as
`/srv/site/current`).

### Adding the line by hand

Run `crontab -e` as the user the site runs as, and add one line with your own paths
(`setup_cron --print` writes it for you):

```
*/5 * * * *  cd /path/to/site && /path/to/venv/bin/python manage.py send_scheduled
```

Then try the part after the five time fields in a shell once: no error means it works.

### Docker

A container normally has no cron inside. Use **one** of these.

**A second container** from the same image, with the same environment as the site. In
`docker-compose.yml`, if the site's service is called `web`:

```yaml
  mailer-scheduler:
    image: your-site-image        # the same image, or the same `build:`, as `web`
    env_file: .env                # the same environment and volumes as `web`
    command: sh -c "while true; do python manage.py send_scheduled; sleep 300; done"
    restart: unless-stopped
```

**Or the server's own cron**, reaching into the running container (`crontab -e` on the server):

```
*/5 * * * *  docker exec your-web-container python manage.py send_scheduled
```

### Managed platforms

Look for "Scheduler" or "Cron jobs" in the platform's dashboard, and add a job:

- **Command:** `python manage.py send_scheduled`
- **Schedule:** every 5 minutes (`*/5 * * * *`)

The job needs the same environment variables and database as the site. If the platform only
offers every 10 minutes, that works too: emails leave up to 10 minutes late. Slower than every 20
minutes makes the admin warn that nothing is running.

### Checking that it works

- `python manage.py setup_cron --status` shows when it last ran, on a server with cron.
- On any hosting, schedule a newsletter to yourself for 10 minutes ahead.
- If something is waiting and the command hasn't run for 20 minutes, the admin says so.

**All times are in your site's time zone** (Django's `TIME_ZONE`), not the time zone of the
admin who is looking.

## Send one newsletter later

On a newsletter's Send page choose the groups, press **Proceed to send**, then under **Or send
it later** pick a date and time.

- It goes to whoever is in those groups **at that moment**: new subscribers are included, and
  people who have unsubscribed are not.
- To edit it or change the time, press **Cancel the schedule** on its Send page.

## Templates

**Prblm Mailer → Email templates** holds designs to start from. **Newsletters → New from
template** makes a draft from one, and **Save as a template** on any newsletter's Send page
turns it into one. A new email is a **copy**: changing a template never changes existing emails.

## Campaigns

A campaign is a series of emails to one audience. Go to **Prblm Mailer → Campaigns** and add
one. Its settings are in three tabs, **Essentials**, **Late joiners** and **Alerts**, and only the
fields your choices use are shown:

| Setting | Meaning |
|---|---|
| **Timing** | *Repeating*: a start date and a number of days between emails. *Custom dates*: a date for each email. |
| **Start date**, **Days between emails** | Repeating campaigns only. Custom dates are set on the campaign's page, next to each email. |
| **Time of day** | When emails go out. A single email can have its own time. |
| **Groups** | Who gets it. Tick none for everyone. |
| **People who join late** | [See below](#people-who-join-late). |

Then, on the campaign's page, add emails (blank or from a template), write each one, and press
**Mark ready**. **Start campaign** works only once every email is ready, and the first date is
still ahead. The campaign ends by itself after its last email.

The page shows what has been sent, what goes next, the expected end date, opens and clicks for
each email, and how far each person has got.

## People who join late

Someone joins late when they enter the audience after the first email went out: a new
subscriber who confirms, or an existing one who is added to a group. For a weekly campaign,
when somebody joins after email 2 of 5:

| Setting | What they get |
|---|---|
| **Only the remaining emails** | 3, 4 and 5, with everyone else. |
| **Start from email 1** | All five, a week apart, running behind everyone else. |
| **Catch up** | 1 and 2 a few days apart (you choose), then 3, 4 and 5 with everyone else. |

- Their first email goes out at the campaign's **next send time**, not the moment they join.
- **Keep open for new people** lets people start after the last email too, like a permanent
  welcome series. It runs until you press **Finish for good**.
- Someone who leaves the group stops getting emails. If they come back, they carry on from
  where they stopped. Unsubscribing stops everything.

## Pausing and editing

A running campaign can't be edited. **Pause to edit** stops all its emails, including those to
people running behind. Then change what you need, mark any new emails ready, and press
**Resume**.

If an email's date passed during the pause, you choose what happens:

- **Move the remaining dates back**: nothing is lost and the gaps stay the same.
- **Send it now**: the other dates stay as they are.
- **Skip it**: nobody else gets it, including people who join later.

An email that has already gone out can be edited too, for people who haven't had it yet. Each
version that was sent is kept.

## Alerts

| Alert | When |
|---|---|
| Not started | The start is near but the campaign hasn't been started. |
| Paused | It's paused and an email is due soon. |
| Failed | A send failed or was held. |
| Finished | The last email has gone out, with the figures so far. |

"Near" and "soon" are the campaign's **Remind me this many days ahead**. Alerts are emailed to
the campaign's own addresses, or else to `PRBLM_MAILER["ALERT_EMAIL"]`. With neither, they only
show in the admin, where they always appear. Each email can be switched off per campaign.

## When something goes wrong

- **The server was down.** Up to 24 hours late, an email still goes out by itself. Later than
  that, a newsletter is **held** and a campaign is **paused**, and you get an alert. People
  running behind in a campaign just get theirs at the next send time, one at a time.
- **Nobody is left to send to.** If no confirmed subscriber is in the chosen groups when an email
  is due, a newsletter is held and a campaign pauses, and you get an alert.
- **A group was deleted.** You get an alert if a campaign or scheduled newsletter was using it. If
  it was the only group, the campaign pauses or the newsletter is held, and nothing goes out until
  you choose the groups again. It never falls back to everyone.
- **Something can't be deleted.** Press **Finish for good** before deleting a campaign, and cancel
  the schedule before deleting a scheduled newsletter. An email that somebody has received can't
  be deleted while its campaign exists.
- **Sending failed.** The campaign pauses, or the newsletter is marked *Failed*. Sending again
  only reaches people who haven't had it.
- **Nobody knows whether it went out**, for example because Mailgun didn't answer. Those people
  are **not** sent it again automatically. Check Mailgun's log, then use **Include them again**
  (or **Send to them again** in a campaign) if it didn't arrive.
