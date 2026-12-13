---
bump: patch
---

- Let a fresh full review verify an unchanged rebased patch after final review. Accept a dropped merge of the old base in range-diff reviews only when Git reproduces its tree without conflicts. Keep that full-review receipt in ledger summaries so a later rebase can range-diff from it, and do not count it as an extra implementation round.
