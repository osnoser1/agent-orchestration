---
bump: patch
---

- Remove URL credentials from `--ref` before they reach command output or new ledger rows. Forge item links also lose their navigation query and fragment. Other URLs retain query and fragment data that can identify the item.
- An item already in review can restart its round count after upgrading if its historic ledger key included URL credentials or forge navigation data. Owner pauses continue to match those refs.
