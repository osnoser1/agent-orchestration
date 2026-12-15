---
bump: patch
---

- Remove URL userinfo and the allowlisted token and signing query parameters from `--ref` before writing output or ledger rows. Forge item links lose their navigation query and fragment. Other URLs retain item identifiers such as Jira's `key`.
- An item already in review can restart its round count after upgrading if its historic ledger key included URL credentials or forge navigation data. Owner pauses continue to match those refs.
