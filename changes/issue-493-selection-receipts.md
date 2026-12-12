---
bump: minor
---
- Use `select --run-id auto` to record a provisional selection and `dispatch-check --selection ID` to bind it to a worker turn in one fewer call.
- Exploratory `select` calls without `--run-id`, `--ref`, or `--plan` leave follow-up and gate state unchanged. They show existing due follow-ups when applicable without creating a resume entry or stamping undated follow-ups.
