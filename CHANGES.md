# Changelog

## 0.2.7 - Generic kept-config migration

- When an existing device configuration is kept, append every missing setting
  from the shipped configuration template.

## 0.2.6 - Best-priced charging windows

- Added `Connection_Logic: Best`, which selects the configured number of
  lowest-priced 15-minute Nord Pool delivery slots each day.
- Added guarded late-start replanning, preserving the remaining schedule when
  too few delivery slots remain to make a useful replacement plan.
- Preserve an installed configuration while adding missing Best-mode settings
  during a keep-config installation.

## 0.2.5 - Delivery-day midnight cache lookup

- Select the price cache by its timestamped Nord Pool delivery slot rather
  than assuming its delivery-date filename matches the current UTC date.
- Fixed price transitions at local midnight for delivery areas east of UTC,
  including Norway.

## 0.2.4 - Guarded GX uninstaller

- Added `uninstall.sh` with a GX identity check, remote ownership validation,
  dry-run mode, and guarded runit cleanup.
- The uninstaller removes only AutoShore's exact `rc.local` entry and service
  symlink, deletes `/data/autoshore` by default, and offers `--keep-data` and
  `--purge-logs` safeguards.

## 0.2.3 - GX timezone schedule display

- Format GUI schedule labels using the GX D-Bus timezone setting, including
  daylight saving time, while leaving all Nord Pool fetch scheduling in UTC.
- Added comprehensive in-source documentation for configuration, scheduling,
  price caching, GX D-Bus services, GUI behavior, and control decisions.

## 0.2.2 - Config hardening, External SoC detection

- Added safe startup validation and live reload for `autoshore.conf`; invalid
  replacements keep the last valid configuration active.
- Separated Nord Pool price caches by zone and currency, and refreshes prices
  when either market setting changes.
- Added required `Use_External_Battery_Soc: Auto/False` configuration.
  `Auto` prefers a valid connected `com.victronenergy.battery.ttyS<n>` source
  and falls back to VE.Bus `/Soc` when the external source is unavailable.
- Added configuration, cache, and SoC-source runtime tests that run without
  GX D-Bus libraries.

## 0.2.1 - Initial git tracked version

- Initial tracked version, no data to show.
