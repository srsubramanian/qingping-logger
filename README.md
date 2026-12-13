# Qingping logger

Saves every reading from the Qingping Air Monitor Lite to your Mac: PM2.5, PM10, CO2, temperature (°C and °F), humidity and battery. Each reading gets a place label (bedroom, car, outside).

It pulls from Qingping's cloud history, so a sync picks up everything the monitor uploaded since the last one. That includes readings taken while your Mac was asleep or the car was away. The cloud part uses only the Python that ships with macOS. The live Bluetooth part needs one package (see below).

Saved files (in `~/QingpingData` by default):

- `readings.csv`: opens in Excel or Numbers
- `readings.sqlite`: for queries
- `places.csv`: your place log
- `state.json`: the last reading saved

## 1. Get your API keys (you do this; never paste them in chat)

1. Make sure the monitor shows up in the Qingping app on your phone.
2. On your Mac, open https://developer.qingping.co and choose **Log In**. Use the same Qingping account as the phone app.
3. Open the permission or access management page and apply for an **App Key** and **App Secret**.

## 2. Save the keys on your Mac

Get the code onto your Mac:

```
git clone https://github.com/srsubramanian/qingping-logger.git ~/Projects/qingping-logger
```

Then create the keys file:

```
mkdir -p ~/.qingping && touch ~/.qingping/credentials.json && chmod 600 ~/.qingping/credentials.json && open -e ~/.qingping/credentials.json
```

In the TextEdit window that opens, paste the following and fill in your two values:

```
{"app_key": "YOUR_APP_KEY", "app_secret": "YOUR_APP_SECRET"}
```

Save and close the file. The `chmod 600` above means only your user can read it.

## 3. Check the connection

```
cd ~/Projects/qingping-logger
python3 qingping_logger.py devices
```

You should see the monitor, its latest readings, and how often it reports.

If it says **No devices**, the monitor may need to be added in Qingping's other app, **Qingping IoT**, using the same account.

## 4. Label where the monitor is

```
python3 qingping_logger.py place bedroom             # from now on
python3 qingping_logger.py place car --at "17:30"    # from 5:30 PM today
python3 qingping_logger.py place outside --at "2026-12-14 08:00"
python3 qingping_logger.py places                    # show the log
```

You can add a label after the fact. Readings get the label that was active at their time, as long as you set it before the next sync.

## 5. Collect

```
python3 qingping_logger.py sync          # once
python3 qingping_logger.py run           # keep going, every 5 minutes (Ctrl+C stops it)
python3 qingping_logger.py latest -n 20  # newest saved readings
```

These options work with any command:

- `--format csv|sqlite|both`: which files to write (default `both`)
- `--data-dir PATH`: where to save them (default `~/QingpingData`)

## 6. Optional: run in the background

1. Edit `qingping.launchd.plist` and replace `YOUR_USER` (run `whoami` to get it).
2. Copy it to `~/Library/LaunchAgents/`.
3. Run `launchctl load ~/Library/LaunchAgents/qingping.launchd.plist`.

To stop it, run `launchctl unload` with the same path.

## In the car (iPhone hotspot)

1. On the iPhone, go to **Settings > Personal Hotspot** and turn on **Allow Others to Join**.
2. Turn on **Maximize Compatibility**. The monitor needs 2.4 GHz.
3. In the Qingping app, switch the monitor's Wi-Fi to the hotspot. It may make you redo Wi-Fi setup.
4. Run `place car` before driving, then `place bedroom` (or wherever) back home.

I haven't confirmed two things yet:

- whether the monitor remembers your home Wi-Fi and the hotspot at the same time
- whether it saves readings while it has no Wi-Fi and uploads them later

Watch for gaps the first time.

## How often it reports

`devices` shows the monitor's report and measure intervals. You can change them, for example to report every 10 minutes and measure every 5:

```
python3 qingping_logger.py set-interval --report 600 --collect 300
```

The report interval must be at least 60 seconds and a whole multiple of the measure interval. Shorter intervals use more battery when the monitor is unplugged.

## Live readings over Bluetooth (for experiments)

The cloud only gets a reading every 15 minutes. The monitor also broadcasts its readings over Bluetooth every few seconds, and your Mac can save those directly when it's nearby. This part needs one package, `bleak`, which goes in a small private Python folder (`.venv`) inside the project:

```
cd ~/Projects/qingping-logger
python3 -m venv .venv
.venv/bin/pip install -r requirements-ble.txt
.venv/bin/python qingping_logger.py ble scan
```

The first time, macOS asks whether Terminal may use Bluetooth. Choose **Allow**. If it never asks and `ble scan` hears nothing, turn Terminal on under **System Settings > Privacy & Security > Bluetooth**.

`ble scan` should list a monitor ending in your MAC with PM2.5, PM10 and CO2 values. Then keep this running in its own Terminal window:

```
.venv/bin/python qingping_logger.py ble log
```

It saves a reading every 5 seconds (`--every` to change) with `source` = `ble`, and shows a live line. Cloud readings have `source` = `cloud`. Both go in the same `readings.csv` and `readings.sqlite`.

## Experiments

Keep `ble log` running in its own Terminal window, and run the experiment
commands in a second window (Cmd+T), or use Start and Stop in Air Lab. The
monitor has to stay within Bluetooth range of the Mac, roughly the next room.


An experiment is an activity you want to measure, like vacuuming a room. Start `ble log` a few minutes early so there's a baseline, then in a second Terminal window:

```
python3 qingping_logger.py experiment start "vacuum bedroom" --place bedroom
python3 qingping_logger.py experiment mark "emptied the bin"
python3 qingping_logger.py experiment stop
python3 qingping_logger.py experiment report --open
```

To record one afterwards, give the times:

```
python3 qingping_logger.py experiment add "vacuum bedroom" --start 10:20 --stop 10:35 --place bedroom
```

`experiment report` prints the baseline (30 minutes before), the peak, and how long after stopping each reading took to come back to baseline. It also writes a page to `~/QingpingData/reports/`, with charts, and `index.html` lists every experiment. While an experiment is running, `ble log` rewrites its page every 30 seconds and the page reloads itself, so you can keep it open in Safari. `experiment list` shows them all.

Experiments are saved in `experiments.csv` and `marks.csv`, and as tables in `readings.sqlite`.

To read the pages on your phone, point the data folder at iCloud Drive, for example `--data-dir ~/Library/Mobile\ Documents/com~apple~CloudDocs/QingpingData`, and open them in the Files app.

## Faster cloud readings (optional)

When you're away from the Mac, Bluetooth can't help. `fast on` asks Qingping to have the monitor measure and upload every minute, and `fast off` puts back what it had before:

```
python3 qingping_logger.py fast on
python3 qingping_logger.py fast off
```

This changes a setting on the monitor. Uploading every minute uses much more battery, so keep it plugged in while it's on. I haven't confirmed the shortest interval the Lite accepts. If Qingping refuses 60 seconds, try `--seconds 300`.

## Watching from anywhere (Air Lab)

Every `sync`, every `ble log` tick and every `experiment` command also writes
`~/QingpingData/live.json` (the last 24 hours plus your experiments). The Air Lab
app, installed from the Claude desktop app on this Mac, reads that file and sends
the readings to your private Air Lab page, so you can watch on your phone or
another computer and start, note or stop an experiment from there. The file stays
out of git.
