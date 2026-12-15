# goodwe.ather

Lightweight EMS helper script for GoodWe ET inverters.

It uses `fast_charging` feature of the inverter to charge battery based Solar Irradiance forecast for a given location.

It is configurable in terms of expected SOC%, as well as weather forecast time window.

Run GoodWeather on a host that can reach the inverter over your local network and Open-Meteo over the internet. A Raspberry Pi or a NAS running Linux works well. The script connects directly to the inverter without using SEMS.

## Run as a daemon

### Example configuration

Save this as `/opt/goodwe.ather/goodweather.yaml` and set the inverter IP and coordinates for your installation.

```yaml
timezone: auto
inverter_ip: 192.168.0.123
location:
  lat: 52.40
  lon: 16.89
refresh_minutes: 15
full_charge_minutes: 150
log_file: /opt/goodwe.ather/goodweather.log

windows:
  - days: [Sunday, Monday, Tuesday, Wednesday, Thursday]
    start: "22:00"
    end: "06:00"
    max_soc: 50
    hours_ahead: 7
  - days: [Friday, Saturday]
    start: "22:00"
    end: "06:00"
    max_soc: 100
  - days: daily
    start: "13:00"
    end: "15:00"
    max_soc: 100
    full_power_charge: true
```

- `location` supplies latitude and longitude for the forecast. With `timezone: auto` (or when `timezone` is omitted), GoodWeather detects the time zone through Open-Meteo and caches it for future starts. The first lookup needs internet access. Set `timezone: Europe/Warsaw` or another IANA time zone to override detection.
- `days` accepts `weekdays` (Monday–Friday), `weekend`, `daily`, an individual day such as `Monday`, or a list such as `[Mon, Wed, Friday]`. Day names are case-insensitive. Quote the times and use non-overlapping windows. For an overnight window, set `end` earlier than `start`. The `days` value selects the start day, so `days: Friday`, `start: "23:00"`, and `end: "02:00"` runs until 02:00 on Saturday.
- `hours_ahead` starts at the configured window end. For example, the afternoon window uses the 15:00–21:00 forecast. The daemon checks the forecast when the window opens and recalculates the target SOC and power every `refresh_minutes` while it is active.
- `full_charge_minutes` estimates how long a 0–100% charge would take at full power. Replace the example value with an estimate for your battery and inverter. `full_power_charge: true` requests full power when the calculated target is 100% and the battery is below it.
- The daemon begins disabling fast charging 15 seconds before the window ends. It logs the forecast breakdown on the first successful forecast of each window and reports status hourly. Leave `log_file` unset to read logs through systemd.

### Install with systemd

On a Linux host with systemd, install Python 3.10 or newer with `venv` support. Run the commands below from the directory containing the project files.

Create a system user:
```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin goodweather
```

Copy the program to `/opt/goodwe.ather/`, create the virtual environment, install the dependencies, and give the service account ownership of the directory. The service needs write access there if you set `log_file` as in the example config:
```bash
sudo mkdir -p /opt/goodwe.ather
sudo cp goodweather.py requirements.txt /opt/goodwe.ather/
sudo python3 -m venv /opt/goodwe.ather/.venv
sudo /opt/goodwe.ather/.venv/bin/pip install -r /opt/goodwe.ather/requirements.txt pyyaml
```

`pyyaml` is needed only for daemon mode (it reads the YAML config) and is not listed in `requirements.txt`.

Save your configuration (see the example above) as `/opt/goodwe.ather/goodweather.yaml`, then apply the ownership:
```bash
sudo chown -R goodweather:goodweather /opt/goodwe.ather
```

Create systemd service `/etc/systemd/system/goodweather.service` with the following contents
```ini
[Unit]
Description=GoodWeather inverter charging scheduler
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=goodweather
ExecStart=/opt/goodwe.ather/.venv/bin/python /opt/goodwe.ather/goodweather.py daemon --config /opt/goodwe.ather/goodweather.yaml
Restart=on-failure
RestartSec=15s

[Install]
WantedBy=multi-user.target
```

Validate the config, then load the unit and enable the service
```bash
sudo -u goodweather /opt/goodwe.ather/.venv/bin/python /opt/goodwe.ather/goodweather.py \
    daemon --config /opt/goodwe.ather/goodweather.yaml --check-config
sudo systemctl daemon-reload
sudo systemctl enable --now goodweather.service
sudo systemctl status goodweather.service
sudo journalctl -u goodweather.service -f
```

For a live test that reads the inverter without changing its settings, run the validation command with `--dry-run` in place of `--check-config` and press Ctrl+C when finished. After a later upgrade or config edit, validate the config and restart the running service with `sudo systemctl restart goodweather.service`.

## One-shot usage

```bash
python3 goodweather.py --inverter-ip 192.168.0.123 --lat 53.272 --lon 16.469
```

### Options

- `--inverter-ip`: The IP of your GoodWe device (default: unset)
- `--lat`, `--lon`: Coordinates of your location (default: unset)
- `--hours-ahead`:  Hours ahead to consider for cloud coverage (default: `6`)
- `--skip-hours`:  Initial hours to skip (assume this time is consumed during charging; default: `2`)
- `--min-soc`: Minimum charge % (default: `15`)
- `--max-soc`: Maximum charge % (default: `95`)
- `--log-file`: Write logs to file instead of stdout (default: unset)
- `--stop`: Immediately stop fast charging (default: `False`)
- `--dry-run`: Allows testing your settings; skips all inverter writes (default: `False`)

### Examples

Run in dry-run mode:

```bash
python3 goodweather.py --inverter-ip 192.168.0.123 --lat 52.380 --lon 16.835 \
    --max-soc 90 --dry-run
```

Stop charging now:

```bash
python3 goodweather.py --inverter-ip 192.168.0.123 --stop
```

Note: _You can use [find_inverter.py](helpers/find_inverter.py) helper script to get IP of your inverter (although it only works on Linux)._

---

## Cron example for one-shot mode

Charge daily during the low tariff periods — 4:00–6:00 AM and 1:00–3:00 PM

```cron
0 4,13 * * * /opt/goodwe.ather/goodweather.py --inverter-ip 192.168.0.123 --lat 52.38 --lon 16.83 --log-file /var/log/goodweather.log
0 6,15 * * * /opt/goodwe.ather/goodweather.py --inverter-ip 192.168.0.123 --stop
```

### Example output from an earlier version
```
python3 goodweather.py --inverter-ip *** --lat 52.38 --lon 16.83 --max-soc 50 --dry-run
2026-03-19 04:00:05,973 [INFO] Using inverter IP: ***
2026-03-19 04:00:05,973 [INFO] Dry-run mode enabled
2026-03-19 04:00:06,530 [INFO] Config: hours=6 skip_hours=2 min_soc=15 max_soc=50
2026-03-19 04:00:06,686 [INFO] Irradiance forecast next 6h:
2026-03-19 04:00:06,686 [INFO]   07:00 -> 234 W/sqm
2026-03-19 04:00:06,687 [INFO]   08:00 -> 255 W/sqm
2026-03-19 04:00:06,687 [INFO]   09:00 -> 276 W/sqm
2026-03-19 04:00:06,687 [INFO]   10:00 -> 230 W/sqm
2026-03-19 04:00:06,688 [INFO]   11:00 -> 156 W/sqm
2026-03-19 04:00:06,688 [INFO]   12:00 -> 114 W/sqm
2026-03-19 04:00:06,688 [INFO] Next sunset: 2026-03-19 18:05
2026-03-19 04:00:06,689 [INFO] Average irradiance: 210.9 W/sqm
2026-03-19 04:00:06,689 [INFO] Irradiance based target SOC: 43%
2026-03-19 04:00:06,689 [INFO] Hours to sunset: 9.19
2026-03-19 04:00:06,689 [INFO] Sunset boost factor: 0.00
2026-03-19 04:00:06,690 [INFO] Final target SOC: 43%
2026-03-19 04:00:07,416 [INFO] Current SOC: 19%
2026-03-19 04:00:07,575 [INFO] Current fast_charging_soc: 66
2026-03-19 04:00:07,575 [INFO] Setting fast_charging_soc to 43%
2026-03-19 04:00:07,576 [INFO] Turning on fast charging
2026-03-19 04:00:07,576 [INFO] Charging towards 43%
```

```
python3 goodweather.py --inverter-ip *** --lat 28.12 --lon -15.43 --max-soc 100 --dry-run --skip-hours 5
2026-03-20 09:05:16,233 [INFO] Using inverter IP: ***
2026-03-20 09:05:16,233 [INFO] Dry-run mode enabled
2026-03-20 09:05:17,604 [INFO] Config: hours=6 skip_hours=5 min_soc=15 max_soc=100
2026-03-20 09:05:17,732 [INFO] Irradiance forecast next 6h:
2026-03-20 09:05:17,732 [INFO]   15:00 -> 886 W/sqm
2026-03-20 09:05:17,733 [INFO]   16:00 -> 758 W/sqm
2026-03-20 09:05:17,733 [INFO]   17:00 -> 571 W/sqm
2026-03-20 09:05:17,733 [INFO]   18:00 -> 343 W/sqm
2026-03-20 09:05:17,734 [INFO]   19:00 -> 110 W/sqm
2026-03-20 09:05:17,734 [INFO]   20:00 -> 2 W/sqm
2026-03-20 09:05:17,734 [INFO] Next sunset: 2026-03-20 19:13
2026-03-20 09:05:17,735 [INFO] Average irradiance: 444.9 W/sqm
2026-03-20 09:05:17,735 [INFO] Irradiance based target SOC: 62%
2026-03-20 09:05:17,735 [INFO] Hours to sunset: 10.13
2026-03-20 09:05:17,736 [INFO] Sunset boost factor: 0.00
2026-03-20 09:05:17,736 [INFO] Final target SOC: 62%
2026-03-20 09:05:18,488 [INFO] Current SOC: 16%
2026-03-20 09:05:18,645 [INFO] Current fast_charging_soc: 45
2026-03-20 09:05:18,645 [INFO] Setting fast_charging_soc to 62%
2026-03-20 09:05:18,646 [INFO] [DRY-RUN] write_setting(fast_charging_soc=62)
2026-03-20 09:05:18,646 [INFO] Turning on fast charging
2026-03-20 09:05:18,647 [INFO] [DRY-RUN] write_setting(fast_charging=1)
2026-03-20 09:05:18,647 [INFO] Charging towards 62%
```

---

## Notes

- You can run this script along with your regular GoodWe TOU feature. The `fast_charging` overrides it when it's on. Once off, inverter relies on TOU settings. You can use it to just boost your charging during bad weather while keeping some minimal settings for sunny summer days.
- Use the inverter's global `max_charge_power` setting if you need an overall charge power limit.
