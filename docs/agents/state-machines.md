# State machines

## Transition table

Define one transition table per lifecycle. Enumerate the states and events
and require a cell for every pair. In TypeScript, use `as const` with
`satisfies` to preserve literals and check coverage. Use the language's
equivalent exhaustive representation elsewhere.

Return a typed error for an illegal transition and leave the state intact.
Encode an intentional self-transition as the destination state.

```ts
type State = 'idle' | 'running';
type Event = 'start' | 'finish';

const transitions = {
  idle: { start: 'running', finish: null },
  running: { start: null, finish: 'idle' },
} as const satisfies Record<State, Record<Event, State | null>>;

function transition(state: State, event: Event) {
  const next = transitions[state][event];
  if (next === null) {
    return { ok: false, error: 'illegal-transition', state, event } as const;
  }
  return { ok: true, state: next } as const;
}
```

## Spec

Write the full state × event matrix as literal cases in the spec. Derive
expected results from the lifecycle contract and exercise the public
transition entry point.

| State | Event | Expected |
| --- | --- | --- |
| idle | start | running |
| idle | finish | illegal-transition |
| running | start | illegal-transition |
| running | finish | idle |

Verify that rejected events preserve the current state. For admission
decisions, apply the [fail-closed rule](../../CODING_STANDARDS.md#fail-closed-admission).
