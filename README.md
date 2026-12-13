# Qingping logger

Saves every reading from the Qingping Air Monitor Lite to your Mac: PM2.5, PM10, CO2, temperature (°C and °F), humidity and battery. Each reading gets a place label (bedroom, car, outside).

It pulls from Qingping's cloud history, so a sync picks up everything the monitor uploaded since the last one. That includes readings taken while your Mac was asleep or the car was away. It uses only the Python that ships with macOS, so there's nothing to install.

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
