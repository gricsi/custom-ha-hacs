# get_history

Lets the agent read how exposed entities changed over a period, from the recorder: each state
with the time it took it. That answers questions about the past that the current state cannot,
like when the heating switched on, how long a pump ran over the weekend, or what the hallway
temperature was last night.

Without it, an agent asked "did the heat pump run while we were away?" can only see that it is
on now, and says it has no history.

Read-only, and only for exposed entities: an entity that is not exposed is refused, and so is a
call with no entities, which the recorder would read as all of them. A result over 500 states is
refused with a hint to narrow the period, because a sensor that reports every few seconds has
thousands of states a day. For numeric sensors over days, use [get_statistics](../get_statistics/README.md).

## Function

```yaml
- spec:
    name: get_history
    title: Read state history
    annotations:
      read_only: true
      destructive: false
      idempotent: true
      open_world: false
    description: >-
      Read how exposed entities changed state over a period, from the recorder: every state
      with the time it took it. Use for questions about the past that the current state cannot
      answer - when something switched on or off, how long it ran, what a value was yesterday.
      Times are ISO 8601; without a timezone they are Home Assistant's local time. Keep the
      period and the entity list small: more than 500 states in total is refused. For numeric
      sensors over days, use get_statistics instead.
    parameters:
      type: object
      properties:
        entity_ids:
          type: array
          items:
            type: string
          description: Exposed entity ids, for example binary_sensor.heat_pump_heating.
        start_time:
          type: string
          description: Start of the period. Default 24 hours ago.
        end_time:
          type: string
          description: End of the period. Default 24 hours after start_time, so give it for longer periods.
      required: [entity_ids]
  function:
    type: native
    name: get_history
```
