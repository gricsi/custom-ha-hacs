# read_dashboard

Lets the agent read your dashboards' card layout, the same YAML the dashboard's **Raw
configuration editor** shows, so it can explain a dashboard, find a broken card, or suggest a
better layout or chart.

Read-only by design: the agent hands you YAML and you paste it into the raw configuration editor
yourself. Administrators only, like `read_config`.

## Function

```yaml
- spec:
    name: read_dashboard
    title: Read dashboard layout
    annotations:
      read_only: true
      destructive: false
      idempotent: true
      open_world: false
    description: >-
      Read the user's Home Assistant dashboards. With no arguments it lists them (id, title,
      mode). With `dashboard` it returns that dashboard's full YAML: views, cards and their
      entities, as the raw configuration editor shows it. Use when the user asks about a
      dashboard's look, a card that is broken or missing, or wants a new card, chart or layout.
      You cannot change dashboards, so give the user card YAML to paste in. Always list first
      instead of guessing an id.
    parameters:
      type: object
      properties:
        dashboard:
          type: string
          description: Dashboard id from the list call; "lovelace" is the default Overview.
  function:
    type: native
    name: read_dashboard
```

## Try it

> Which entities are missing from my Overview dashboard?

> Look at my heating dashboard and add a 24-hour temperature graph card for it.

## What it returns

```json
{"dashboard": "futes", "auto_generated": false, "truncated": false, "yaml": "title: Fűtés\nviews: ..."}
```

An Overview that Home Assistant still generates automatically returns `auto_generated: true` and no
YAML. Dashboards longer than 60,000 characters are truncated (`truncated: true`).

## Notes

- Card configs can contain URLs (iframe and webpage cards). Whatever is in the dashboard is sent to
  Lumo, so keep credentials out of card URLs.
