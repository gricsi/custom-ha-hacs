# get_statistics

Lets the agent read the recorder's long-term statistics of exposed sensors: per hour, day, week
or month, the mean, minimum and maximum of a measurement, or how much a meter went up. These are
what the Energy dashboard and statistics graphs show, and they are kept for years, unlike state
history, which the recorder purges after ten days by default.

That is what consumption and trend questions need — how many kWh the house used each day this
week, the average indoor temperature last month — without reading thousands of raw states.

Read-only, and only for exposed entities, like [get_history](../get_history/README.md). Only
sensors with a state class have statistics; for on/off entities use get_history.

## Function

```yaml
- spec:
    name: get_statistics
    title: Read long-term statistics
    annotations:
      read_only: true
      destructive: false
      idempotent: true
      open_world: false
    description: >-
      Read the recorder's long-term statistics of exposed sensors, per period: the change of
      a meter (such as energy in kWh), or the mean, min and max of a measurement. Kept for
      years, so use it for consumption, averages and trends over days or longer. Only sensors
      with a state class have statistics; for on/off entities use get_history. Times are
      ISO 8601; without a timezone they are Home Assistant's local time. In the result, start
      and end of each period are Unix timestamps in seconds.
    parameters:
      type: object
      properties:
        statistic_ids:
          type: array
          items:
            type: string
          description: Exposed sensor entity ids, for example sensor.house_energy_consumption.
        start_time:
          type: string
          description: Start of the period. Default 24 hours ago.
        end_time:
          type: string
          description: End of the period. Default now.
        period:
          type: string
          enum: [5minute, hour, day, week, month]
          description: Length of each row. Default day.
        types:
          type: array
          items:
            type: string
            enum: [change, mean, min, max, sum, state]
          description: >-
            What to return per period. Default change, the right one for meters; use mean, min
            and max for measurements such as temperature.
      required: [statistic_ids]
  function:
    type: native
    name: get_statistics
```
