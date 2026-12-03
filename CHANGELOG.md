# Changelog

## 1.0.1

- Validate complete TCP replies before updating entities. Failed or incomplete polls mark sensors unavailable instead of reporting false zeroes or switch states. A complete poll restores availability.
- Restore energy totals before publishing them at startup. Skip energy estimates across failed polls or long gaps. Existing Mega 2 entity IDs and energy definitions are unchanged.
- Close the TCP connection on unload or failed setup, and distinguish rejected device credentials from connectivity errors.
- Add HACS custom-repository metadata and a Home Assistant regression test for polling failures, recovery, and restart.

### Credit and scope

Thanks to [czielin](https://github.com/czielin) for the improvements in the [ha-oupes fork](https://github.com/czielin/ha-oupes). This Mega 2 update follows the fork’s lead on socket cleanup, separate authentication and connection errors, HACS packaging, and automated tests. The stricter reply validation and energy restoration fixes were implemented here for the Mega 2.

The fork also adds Exodus 2400 support and separate output readings for that model. Those changes were not merged; this repository remains Mega 2 only.

### Verification

The regression test passed on Home Assistant Core 2026.12.0 with a simulated device. The integration was also installed on Home Assistant Core 2026.11.3 with a physical Mega 2: all 14 existing entities and all three energy totals were preserved across restart.
