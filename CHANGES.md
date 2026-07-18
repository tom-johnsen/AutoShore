# Changelog

## 0.2.1 - Initial git tracked version

- Initial tracked version, no data to show.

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

## 0.2.3 - GX timezone schedule display

- Format GUI schedule labels using the GX D-Bus timezone setting, including
  daylight saving time, while leaving all Nord Pool fetch scheduling in UTC.
- Added comprehensive in-source documentation for configuration, scheduling,
  price caching, GX D-Bus services, GUI behavior, and control decisions.
