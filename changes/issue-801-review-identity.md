---
bump: patch
---

- Reject self-review through regional routes, provider routes, nested tags and quantization variants. A model ID that extends another catalog ID, such as `engine-a-mini` for `engine-a`, counts as that model for review independence, with no override. `check` names such IDs and suggests an aliases edit for routes to one model.
- Key numeric size tags by model and size, ignoring any route before the model and a terminal Q2–Q8 `_K`/`_0`/`_1` encoding, FP16 or BF16. Different weights with bare Ollama size tags, such as `qwen3:30b` and `qwen3:8b`, can review each other. Two tags with other suffixes after the size, such as `-iq4_xs`, `-it-qat` or a custom suffix, count as distinct identities.
- Skip the author's offers before asking for paid or emergency review access. `--full` explains which offers were excluded, and names coordinator offers as unable to review.
