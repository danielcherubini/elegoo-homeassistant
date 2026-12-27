# Spoolman Integration

Track filament usage per spool by pushing data from this integration into [Spoolman](https://github.com/Donkie/Spoolman) via its REST API and the [Spoolman Home Assistant](https://github.com/Disane87/spoolman-homeassistant) integration.

There are three approaches depending on your printer and firmware:

| Printer | Firmware | Method | Per-Slot | Live Tracking |
|---------|----------|--------|----------|---------------|
| Centauri Carbon 2 | Stock | [Automated, from the printer's G-code](#centauri-carbon--centauri-carbon-2--automated-per-slot-tracking) | Yes (4 Canvas slots) | No (on complete) |
| Centauri Carbon | Stock | [Automated, from the printer's G-code](#centauri-carbon--centauri-carbon-2--automated-per-slot-tracking) | Yes (4 Canvas slots) | No (on complete) |
| Centauri Carbon | OpenCentauri | [Total Extrusion sensor](#centauri-carbon-with-opencentauri-firmware) | No (single spool) | Yes (every 100mm) |
| Centauri Carbon | Stock, G-code not readable | [Filename template workaround](#centauri-carbon--stock-firmware-filename-workaround-g-code-not-readable-single-filament-print) | No (single spool) | No (on complete) |

All approaches require:

* [Spoolman Home Assistant](https://github.com/Disane87/spoolman-homeassistant) integration installed and configured
* Spoolman filament `name` values that match the filament preset names in ElegooSlicer
* A `rest_command` in `configuration.yaml` for the CC2/CC1 automations to query the Spoolman API (see [prerequisites](#prerequisites) below)

---

## Centauri Carbon & Centauri Carbon 2 — Automated Per-Slot Tracking

### Architecture

```mermaid
flowchart LR
  subgraph cc2Flow [CC1 & CC2 - Per-Slot from the printer's G-code]
    Slicer2[ElegooSlicer] -->|upload| CC2Printer[Printer]
    CC2Printer -->|"G-code, read after the print ends"| HAElegoo2[HA Elegoo Integration]
    CC2Printer -->|"MQTT / WebSocket"| HAElegoo2
    HAElegoo2 -->|"A1-A4 sensors, with task id and result"| Auto2[Spoolman Push Automation]
  end

  subgraph cc1Flow [CC1, G-code not readable - Filename Workaround]
    Slicer1["ElegooSlicer (custom filename)"] -->|upload| CC1Printer[CC1 Printer]
    CC1Printer -->|MQTT| HAElegoo1[HA Elegoo Integration]
    HAElegoo1 -->|"filename cached by existing automation"| Auto1[Spoolman Push Automation]
  end

  SpoolmanServer["Spoolman Server"]

  Auto2 -->|"rest_command: find spool by name"| SpoolmanServer
  Auto1 -->|"rest_command: find spool by name"| SpoolmanServer
  Auto2 -->|"spoolman.use_spool_filament"| SpoolmanHA[Spoolman HA Integration]
  Auto1 -->|"spoolman.use_spool_filament"| SpoolmanHA
  SpoolmanHA --> SpoolmanServer
```

When a print ends, the integration reads the print's G-code back from the printer and parses `; filament used [g]` and `; filament_settings_id` from it to determine how much each Canvas slot used and what filament was loaded. Both printers serve the uploaded file byte for byte on stock firmware (verified on Centauri Carbon 2 02.01.01.07 and 02.01.01.13, and Centauri Carbon V1.4.49), but only while idle: they refuse to send a file while printing, so the read waits for the print to end and takes about a second.

If you run the [elegoo-printer-proxy](https://github.com/lantern-eight/elegoo-printer-proxy) and set its URL in the integration options, the proxy supplies the same data instead, captured as each file is uploaded, and the printer is not asked.

The integration exposes this data as sensors. Reading the G-code from the printer is on by default; untick **Download G-code from the printer** (Settings → Devices & services → Elegoo → Configure) to turn it off:

> **This chain applies to both printers.** Examples below use the CC2's
> entity ids; for a Centauri Carbon (CC1), substitute `centauri_carbon_`
> for `centauri_carbon_2_` in every entity id, create a matching
> `input_text.centauri_carbon_last_pushed_task_id` helper, and duplicate the
> push automation once per printer.

**Per-slot sensors** (created when the G-code is read from the printer, the default, or when a proxy URL is configured):
* `sensor.centauri_carbon_2_a1_grams` through `a4_grams` — per-slot weight the
  print used. Each carries the print it belongs to as attributes: `task_id`,
  `filename`, `print_result` (`complete`, `stopped` or `error` once the print
  ends) and `usage`, which says what the weight stands for:
    - `whole_print`: the print completed, so it used the slicer's full figure
    - `until_stop`: the print stopped early, and the weight is an estimate of
      what it used up to `stopped_at_layer`; the slicer's full figure is in
      `planned_grams`
    - `planned`: the print stopped early but no estimate could be made (the
      data came from the proxy, or the file has no layer markers), so the
      weight is the slicer's full figure
    - empty while the print runs

  `filament_name` is the slicer's name for the filament those grams belong
  to. A1–A4 follow the G-code's filament order (the first filament is A1),
  and the printers do not report which tray each filament was printed from.
  So when a print sends a filament to another tray, the `a1_name` sensor
  (the spool loaded in tray 1) can describe a different filament from A1's
  grams. `filament_name` always matches the grams, and the push automation
  below deducts by it.
* `sensor.centauri_carbon_2_a1_cubic_centimeters` through
  `a4_cubic_centimeters` — per-slot volume
* `sensor.centauri_carbon_2_a1_length_millimeters` through
  `a4_length_millimeters` — per-slot filament length
* `sensor.centauri_carbon_2_total_filament_cost` — total cost from slicer settings
* `sensor.centauri_carbon_2_total_filament_changes` — number of
  filament changes in the print

**Canvas sensors** (always created for CC2, enhanced by the G-code data when available):
* `sensor.centauri_carbon_2_a1_name` through `a4_name` — the filament
  loaded in that Canvas tray, falling back to the slicer's name from the
  G-code
* `sensor.centauri_carbon_2_a1_color` through `a4_color` — filament
  hex color (from MQTT file detail or Canvas tray)

### How it works

1. ElegooSlicer uploads the gcode to the printer
2. When the print ends, the HA integration reads the G-code from the printer (or asks the proxy, when its URL is set) → per-slot sensors populate, with the print's task id and how it ended
3. The sensors keep that data until the next print starts
4. Once the data is in, the push automation matches each filament name to a Spoolman spool and calls `spoolman.use_spool_filament`, once per task id

**A print that stops early** (cancelled on the screen or from Home Assistant,
or stopped by an error) is estimated rather than skipped. The integration
remembers the last layer the printer reported, then follows the G-code's
extrusion for each filament up to that layer. It counts that layer as half done
and the filament changes the printer purged on the way. It then scales the
slicer's figures for each slot by that share, so a print stopped halfway up
uses about half its filament, by slot. The estimate is close (within about
one layer), not exact.

A print seen before Home Assistant shuts down is saved and picked up when
Home Assistant returns, even if it ended meanwhile: the printer's print
history says how it ended. A print that both starts and ends while Home
Assistant is down is not covered.

**When nothing is deducted.** The push only deducts a print whose `usage` is
`whole_print` or `until_stop`, and otherwise does nothing, without a
notification. That happens when a print ended unseen (Home Assistant was down,
or the printer was out of reach) and its print history could not say how it
ended: the history no longer has it, the printer could not be reached for it,
or it reported an end the integration does not know. The integration logs a
warning naming the print in those cases. If a print was not deducted, check
the `usage` attribute of its A1 grams sensor, and deduct it by hand in
Spoolman.

### Prerequisites

* Nothing extra for the per-slot data on stock firmware: **Download G-code from the printer** is on by default (alternatively, [elegoo-printer-proxy](https://github.com/lantern-eight/elegoo-printer-proxy) running, with its URL in the integration options)
* Spoolman filament names matching ElegooSlicer filament preset names
* The following `rest_command` added to your `configuration.yaml` (reload or restart HA after adding):
    - The automations query the Spoolman server directly via rest_command for spool lookup, then use the HA service for deduction

```yaml
rest_command:
  spoolman_find_spools_by_name:
    url: "http://YOUR_SPOOLMAN_HOST:7912/api/v1/spool?filament.name={{ filament_name | urlencode }}&allow_archived=false"
    method: GET
    content_type: "application/json"
```

### Required helpers

Add a text helper that remembers the last print pushed to Spoolman, so the
same print is never deducted twice (Settings → Devices & Services → Helpers
→ Create helper → Text, or in YAML):

```yaml
input_text:
  centauri_carbon_2_last_pushed_task_id:
    name: "Centauri Carbon 2 Last Pushed Task Id"
```

It is needed because the per-slot sensors are written again for a print that
was already pushed: a Home Assistant restart, an integration reload (saving
the printer's options does one) or the printer dropping off Wi-Fi rewrites
them, so without the helper that print's filament would be deducted again.

**Migrating from the cache version:** this chain no longer needs a cache,
because the per-slot sensors now keep a finished print's data until the next
print starts. Delete the **Cache CC2 Slot Data** and **Reset CC2 Slot Cache
on New Job** automations and the `sensor.centauri_carbon_2_cached_slot_data`
template sensor, keep the text helper, and replace the push automation with
the one below.

### Optional: Per-slot Spoolman remaining weight sensors

These template sensors cross-reference each Canvas slot's filament
name against Spoolman to show how much filament remains on the
matching spool. Useful for dashboards — you can see at a glance
whether any loaded spool is running low before starting a print.

```yaml
template:
  - sensor:
      - name: "Centauri Carbon 2 A1 Spoolman Grams"
        unique_id: centauri_carbon_2_a1_spoolman_grams
        unit_of_measurement: "g"
        state: >
          {% set slot_name = states('sensor.centauri_carbon_2_a1_name') %}
          {% if slot_name in ['unknown','unavailable',''] %}
            unknown
          {% else %}
            {% set match = states.sensor
              | selectattr('entity_id', 'search', 'spoolman')
              | selectattr('attributes.filament_name', 'defined')
              | selectattr('attributes.filament_name', 'eq', slot_name)
              | rejectattr('attributes.archived', 'eq', true)
              | sort(attribute='attributes.remaining_weight', reverse=true)
              | list %}
            {{ match[0].attributes.remaining_weight | float(0) | round(1)
               if match | length > 0 else 'unknown' }}
          {% endif %}
        attributes:
          slot_name: "{{ states('sensor.centauri_carbon_2_a1_name') }}"
          slot_color: "{{ states('sensor.centauri_carbon_2_a1_color') }}"
```

Repeat for A2–A4 (change `a1` to `a2`, `a3`, `a4` in each
sensor). These sensors pick the spool with the highest remaining
weight when multiple spools share the same filament name.

### Shared script: Update Spoolman From Filament Name

Both the CC2 and CC1 automations use this reusable script. It
queries the Spoolman REST API directly for non-archived spools
matching the filament name, then **cascades** the deduction across
them: lowest remaining weight first (random tie-break for equal
weights), draining each spool to 0 before moving to the next,
until the full usage is exhausted.

If no spool matches, a persistent notification is created. If the
total available across all matching spools is less than the usage,
every matching spool is drained to 0 and an "insufficient spool
weight" notification fires with the unaccounted gram count.

> **Why REST instead of HA entities?** The Spoolman HA integration
> (as of v1.3.0) creates filament-level entities
> (`sensor.spoolman_filament_N`), and may not create spool-level
> entities. The filament entity's `id` attribute is a filament ID,
> not a spool ID — passing it to `use_spool_filament` would deduct
> from the wrong spool. Querying the REST API returns actual spool
> objects with correct spool IDs.

```yaml
update_spoolman_from_filament_name:
  alias: Update Spoolman From Filament Name
  mode: queued
  max: 10
  fields:
    filament_name:
      required: true
      name: Filament Name
      description: Must match the Spoolman filament name exactly.
      selector:
        text:
    use_weight:
      required: true
      name: Use Weight (grams)
      selector:
        number:
          min: 0
          max: 100000
          step: 0.01
          unit_of_measurement: g
  sequence:
    - action: rest_command.spoolman_find_spools_by_name
      data:
        filament_name: "{{ filament_name }}"
      response_variable: spool_response

    # Build the cascade list: keep spools with positive remaining_weight,
    # attach a random _jitter, sort by jitter then by remaining_weight.
    # Jinja's sort is stable, so the second sort preserves random order
    # within each weight tier (e.g. five 1000g spools end up in random
    # order).
    - variables:
        sorted_spools: >
          {% set raw = spool_response.content if spool_response.status == 200
              else '[]' %}
          {% set spools = raw if (raw is iterable and raw is not string)
              else (raw | from_json(default=[])) %}
          {% set ns = namespace(items=[]) %}
          {% for s in spools %}
            {% set w = s.remaining_weight | float(0) %}
            {% if w > 0 %}
              {% set ns.items = ns.items
                  + [dict(s, _jitter=range(0, 99999) | random)] %}
            {% endif %}
          {% endfor %}
          {{ (ns.items | sort(attribute='_jitter'))
                | sort(attribute='remaining_weight') }}
        total_available: >
          {% set raw = spool_response.content if spool_response.status == 200
              else '[]' %}
          {% set spools = raw if (raw is iterable and raw is not string)
              else (raw | from_json(default=[])) %}
          {{ spools | map(attribute='remaining_weight')
                   | map('float', 0) | sum | round(4) }}
        remaining_use: "{{ use_weight | float(0) | round(4) }}"

    - choose:
        # No candidate spools: warn and bail.
        - conditions:
            - condition: template
              value_template: "{{ sorted_spools | length == 0 }}"
          sequence:
            - action: persistent_notification.create
              data:
                title: "Spoolman: No matching spool"
                message: >
                  Could not find a non-archived Spoolman spool with filament
                  name "{{ filament_name }}". The print used {{ use_weight }}g
                  that was not tracked.

        # Cascade: walk sorted spools, draining each to 0 before moving on
        # until remaining_use is exhausted.
        - conditions:
            - condition: template
              value_template: "{{ sorted_spools | length > 0 }}"
          sequence:
            - repeat:
                for_each: "{{ sorted_spools }}"
                sequence:
                  - variables:
                      spool_remaining: >-
                        {{ repeat.item.remaining_weight
                           | float(0) | round(4) }}
                      to_deduct: >-
                        {{ 0 if (remaining_use | float(0)) <= 0
                              else ([remaining_use | float(0),
                                     spool_remaining | float(0)] | min) }}
                  - choose:
                      - conditions:
                          - condition: template
                            value_template: "{{ to_deduct | float(0) > 0 }}"
                        sequence:
                          - action: spoolman.use_spool_filament
                            data:
                              id: "{{ repeat.item.id | int }}"
                              use_weight: "{{ to_deduct | float(0) | round(2) }}"
                          - variables:
                              remaining_use: >-
                                {{ ((remaining_use | float(0))
                                    - (to_deduct | float(0)))
                                   | round(4) }}

            # Insufficient total: every matching spool was drained to 0 but
            # there's still unaccounted usage.
            - choose:
                - conditions:
                    - condition: template
                      value_template: "{{ (remaining_use | float(0)) > 0.01 }}"
                  sequence:
                    - action: persistent_notification.create
                      data:
                        title: "Spoolman: Insufficient spool weight"
                        message: >
                          Print used {{ use_weight }}g of "{{ filament_name }}"
                          but only {{ total_available }}g was available across
                          {{ sorted_spools | length }} spool(s). All matching
                          spools drained to 0;
                          {{ (remaining_use | float(0)) | round(2) }}g
                          unaccounted. Verify physical spools and adjust
                          Spoolman manually.
```

### Automation: CC2 Spoolman Update

Pushes what a print used to Spoolman for each slot that consumed filament,
once the per-slot data for that print is in: the whole print when it
completed, the estimate up to the stop when it stopped early.

It triggers on the per-slot sensors, not on `print_status`: the G-code is read
after the print ends, so the data arrives a moment after `complete`. Each run
waits a moment first, so the push sees all four slots of the same read. Runs
queue rather than restart: a push that has started always finishes, even if a
sensor updates or the printer drops off Wi-Fi while Spoolman is answering.

The push happens only when the sensors' `usage` is `whole_print` or
`until_stop` (a `planned` figure is the slicer's plan for a print that did not
finish, not what it used), and only once per task id: the task id is recorded in the text helper before pushing,
and a print whose task id is already there is skipped. Re-printing the same
file gets a new task id, so it is deducted again.

```yaml
alias: CC2 Spoolman Update
mode: queued
max: 10
max_exceeded: silent
triggers:
  - entity_id:
      - sensor.centauri_carbon_2_a1_grams
      - sensor.centauri_carbon_2_a2_grams
      - sensor.centauri_carbon_2_a3_grams
      - sensor.centauri_carbon_2_a4_grams
    trigger: state
actions:
  - delay: "00:00:02"
  - variables:
      task_id: "{{ state_attr('sensor.centauri_carbon_2_a1_grams', 'task_id') }}"
      slots:
        - name: >-
            {{ state_attr('sensor.centauri_carbon_2_a1_grams', 'filament_name')
               or states('sensor.centauri_carbon_2_a1_name') }}
          grams: "{{ states('sensor.centauri_carbon_2_a1_grams') }}"
        - name: >-
            {{ state_attr('sensor.centauri_carbon_2_a2_grams', 'filament_name')
               or states('sensor.centauri_carbon_2_a2_name') }}
          grams: "{{ states('sensor.centauri_carbon_2_a2_grams') }}"
        - name: >-
            {{ state_attr('sensor.centauri_carbon_2_a3_grams', 'filament_name')
               or states('sensor.centauri_carbon_2_a3_name') }}
          grams: "{{ states('sensor.centauri_carbon_2_a3_grams') }}"
        - name: >-
            {{ state_attr('sensor.centauri_carbon_2_a4_grams', 'filament_name')
               or states('sensor.centauri_carbon_2_a4_name') }}
          grams: "{{ states('sensor.centauri_carbon_2_a4_grams') }}"
  # An ended print whose figures are what it used, not yet pushed. When its
  # usage could not be worked out (see "When nothing is deducted" above),
  # this fails and nothing is deducted for that print.
  - condition: template
    value_template: >
      {{ task_id not in [none, '']
         and state_attr('sensor.centauri_carbon_2_a1_grams', 'usage')
             in ['whole_print', 'until_stop']
         and slots | selectattr('grams', 'is_number') | list | length > 0
         and task_id != states('input_text.centauri_carbon_2_last_pushed_task_id') }}
  # Recorded before pushing, so a repeat can never deduct twice.
  - action: input_text.set_value
    target:
      entity_id: input_text.centauri_carbon_2_last_pushed_task_id
    data:
      value: "{{ task_id }}"
  - repeat:
      for_each: "{{ slots }}"
      sequence:
        - if:
            - condition: template
              value_template: >
                {{ repeat.item.grams | float(0) > 0
                   and repeat.item.name not in ['', 'unknown', 'unavailable'] }}
          then:
            - action: script.update_spoolman_from_filament_name
              data:
                filament_name: "{{ repeat.item.name }}"
                use_weight: "{{ repeat.item.grams | float | round(2) }}"
```

---

## Centauri Carbon — Stock Firmware Filename Workaround (G-code not readable, single filament print)

> **Skip this section if the per-slot sensors fill in when a print
> starts.** On stock firmware the integration reads the CC1's G-code just
> like the CC2's (verified on V1.4.49), so the CC1 gets full per-slot
> tracking through the same chain as the CC2, [documented
> above](#centauri-carbon--centauri-carbon-2--automated-per-slot-tracking).
> The same applies if you run the gcode capture proxy.

This workaround is for a Centauri Carbon whose G-code cannot be read (the **Download G-code from the printer** option is off, or a firmware that does not serve its files) and that has no Total Extrusion sensor. It embeds the filament name and planned weight into the filename using ElegooSlicer template variables, then parses them on print complete. It tracks a single filament per print (no per-slot breakdown). Works for CC1's without a canvas, or single filament print.

### ElegooSlicer setup

Set the output filename format in your CC1 printer profile to:

```
[anything]_{filament_preset[0]}_{total_weight}g
```

This produces filenames like `CC1_benchy_ElegooPLA-Basic-White_2.50g.gcode`. The `CC1_` prefix comes from naming your model files with that prefix (e.g. `CC1_benchy.stl`).

**Parsing relies on filament preset names being hyphenated (no underscores).** Model names can contain underscores. The parser splits from the right: the last `_`-separated token is the weight (`2.50g`), the second-to-last is the filament name (`ElegooPLA-Basic-White`).

The `{total_weight}` and `{filament_preset[0]}` variables are available in ElegooSlicer filename templates.

### Prerequisites

* The shared `script.update_spoolman_from_filament_name` from the [CC2 section above](#shared-script-update-spoolman-from-filament-name)
* An `input_text` helper: `input_text.centauri_carbon_last_file` (max length 255)
* An `input_text` helper that remembers the last print pushed to Spoolman:
  `input_text.centauri_carbon_last_pushed_task_id`. A restart, an integration
  reload or a Wi-Fi drop takes `print_status` through `unavailable` and back to
  `complete`, which would otherwise deduct the same print again
* The "Cache 3D Print Filename" automation below — the printer's
  `file_name` sensor clears on print complete, so the filename
  must be cached when it first appears

### Automation: Cache 3D Print Filename

Caches the filename from the printer's `file_name` sensor into an
`input_text` helper when a new job is loaded. Both the CC1 Spoolman
automation and notification automations read this helper after the
print completes (by which time the printer's own sensor has
cleared).

```yaml
alias: Cache 3D Print Filename
mode: parallel
triggers:
  - entity_id:
      - sensor.centauri_carbon_file_name
    trigger: state
conditions:
  - condition: template
    value_template: >
      {{ trigger.to_state.state
            not in ['unknown', 'Unknown', 'unavailable', 'Unavailable', ''] }}
actions:
  - action: input_text.set_value
    target:
      entity_id: input_text.centauri_carbon_last_file
    data:
      value: "{{ trigger.to_state.state }}"
```

> **Tip:** If you have multiple printers, add all `file_name`
> sensor entities to the trigger list and use a template for the
> target entity ID:
> ```yaml
> target:
>   entity_id: >
>     input_text.{{ trigger.entity_id
>       | replace('sensor.','')
>       | replace('_file_name','_last_file') }}
> ```

### Automation: CC1 Spoolman Update

```yaml
alias: CC1 Spoolman Update
mode: single
triggers:
  - entity_id:
      - sensor.centauri_carbon_print_status
    to: complete
    trigger: state
conditions:
  # Already deducted: a restart, reload or Wi-Fi drop re-fires `to: complete`.
  - condition: template
    value_template: >
      {{ states('sensor.centauri_carbon_task_id')
         != states('input_text.centauri_carbon_last_pushed_task_id') }}
actions:
  # Recorded before pushing, so a repeat can never deduct twice.
  - action: input_text.set_value
    target:
      entity_id: input_text.centauri_carbon_last_pushed_task_id
    data:
      value: "{{ states('sensor.centauri_carbon_task_id') }}"
  - variables:
      filename: >
        {{ states('input_text.centauri_carbon_last_file') | replace('.gcode', '') }}
      parts: "{{ filename.split('_') }}"
      weight_grams: "{{ parts[-1] | replace('g', '') | float(0) }}"
      filament_name: "{{ parts[-2] | default('') }}"
  - choose:
      - conditions:
          - condition: template
            value_template: >
              {{ weight_grams > 0
                 and filament_name != ''
                 and '-' in filament_name }}
        sequence:
          - action: script.update_spoolman_from_filament_name
            data:
              filament_name: "{{ filament_name }}"
              use_weight: "{{ weight_grams | float | round(2) }}"
    default:
      - action: persistent_notification.create
        data:
          title: "Spoolman: CC1 filename parse failed"
          message: >
            Could not parse filament name and weight from filename
            "{{ states('input_text.centauri_carbon_last_file') }}".
            Expected format: [model]_[FilamentName-With-Hyphens]_[weight]g.gcode
```

---

## Centauri Carbon with OpenCentauri Firmware

The Total Filament Used sensor is available on the Centauri Carbon with the [OpenCentauri](https://docs.opencentauri.cc/patched-firmware/) firmware (and on the stock Centauri Carbon 2 firmware). This enables live tracking — usage is pushed to Spoolman every 100mm of extruded filament during a print.

When using the Centauri Carbon, install OpenCentauri firmware first. Only the patched version is required. If you already had this integration installed before installing OpenCentauri, remove and re-add your printer so the Total Filament Used sensor is made available.

> **Note:** The automations below use manual spool ID selection. They have not been tested with the Centauri Carbon 2 and filament change is not automated. For the CC2, consider using the [automated per-slot tracking](#centauri-carbon--centauri-carbon-2--automated-per-slot-tracking) instead.

### Required helpers

* **Current Spool ID** — Input Number (`input_number.current_spool_id`) with min 0, max 1000000
* **Current Spool** — Template Select (`select.current_spool`) for user-friendly spool selection:
    * State:
    ```jinja
     {%
     set spool = 'sensor.spoolman_spool_' ~ states('input_number.current_spool_id') | default(0) | int 
     %}
     {% if spool == 'sensor.spoolman_spool_0' %}
     {{ '0: Unknown' }}
     {% else %}
     {% set id = state_attr(spool, 'id') | default(0) | int %}
     {% set vendor = state_attr(spool, 'filament_vendor_name') | default('') %}
     {% set material = state_attr(spool, 'filament_material') | default('') %}
     {% set name = state_attr(spool, 'filament_name') | default('') %}
     {% set location = state_attr(spool, 'location') %}
     {% set weight = state_attr(spool, 'remaining_weight')|round(0) ~ ' g' %}
     {% if location %}
     {% set extra = weight + ' - ' + location %}
     {% else %}
     {% set extra = weight %}
     {% endif %}
     {{ id ~ ': ' + vendor + ' ' + material + ' ' + name + ' (' + extra + ')' }}
     {% endif %}
    ```
    * Available Options:
    ```jinja
     {% set spools = integration_entities('spoolman') | select('match', 'sensor.spoolman_spool_[0-9]+$') | list %}
     {% set ns = namespace(x=['0: Unknown']) %}
     {% for spool in spools -%}
     {% set location = state_attr(spool, 'location') %}
     {% set text = state_attr(spool, 'id') ~ ': ' + state_attr(spool, 'filament_vendor_name')|default('') + ' ' + state_attr(spool, 'filament_material')|default('') + ' ' + state_attr(spool, 'filament_name')|default('') %}
     {% if location %}
     {% set extra = ' (' ~ state_attr(spool, 'remaining_weight')|round(0) + ' g - ' + location + ')' %}
     {% else %}
     {% set extra = ' (' ~ state_attr(spool, 'remaining_weight')|round(0) + ' g)' %}
     {% endif %}
     
     {% set ns.x = ns.x + [text + extra] %}
     {%- endfor %}
     {{ ns.x }}
    ```
    * Actions on Select
       - Action: Input Number: Set
          - Target: Current Spool ID
          - Value:
           ```jinja2
           {{ option.split(':')[0]|int }}
           ```

* **Accumulated Spool Usage** — Input Number (`input_number.accumulated_spool_usage`) with min 0, max 1000000
* **Diff Accumulated Spool Usage** — Template Number (`number.diff_accumulated_spool_usage`), min 0, max 1000000, unit mm:
    ```jinja
    {{ states('sensor.centauri_carbon_total_extrusion')  | float(0) - states('input_number.accumulated_spool_usage') | float(0) }}
    ```

### Script: Update Spool Usage

```yaml
sequence:
  - action: spoolman.use_spool_filament
    metadata: {}
    data:
      id: "{{ states(current_spool_id) }}"
      use_length: "{{ states(current_extrusion) }}"
fields:
  current_spool_id:
    required: true
    selector:
      entity:
        multiple: false
        filter:
          domain: input_number
    name: Current Spool ID
  current_extrusion:
    required: true
    selector:
      entity:
        multiple: false
        filter:
          domain: number
    name: Current Extrusion
alias: Update Spool Usage
description: ""
mode: queued
max: 100
```

### Automation: Update Spool Usage

Updates every 100mm of extruded filament during a print, and pushes the final usage when printing is done:

```yaml
alias: Update Spool Usage
description: ""
triggers:
  - trigger: state
    entity_id:
      - sensor.centauri_carbon_total_extrusion
    id: extrusion
  - trigger: state
    entity_id:
      - sensor.centauri_carbon_print_status
    id: idle
    from:
      - printing
    to:
      - idle
  - trigger: state
    entity_id:
      - sensor.centauri_carbon_print_status
    id: complete
    from:
      - printing
    to:
      - complete
  - trigger: state
    entity_id:
      - sensor.centauri_carbon_print_status
    id: stopped
    to:
      - stopped
conditions:
  - condition: numeric_state
    entity_id: input_number.current_spool_id
    above: 0
actions:
  - choose:
      - conditions:
          - condition: numeric_state
            entity_id: number.diff_accumulated_spool_usage
            above: 100
          - condition: trigger
            id:
              - extrusion
        sequence:
          - action: script.update_spool_usage
            metadata: {}
            data:
              current_spool_id: input_number.current_spool_id
              current_extrusion: number.diff_accumulated_spool_usage
          - action: input_number.set_value
            metadata: {}
            target:
              entity_id: input_number.accumulated_spool_usage
            data:
              value: >-
                {{ states('sensor.centauri_carbon_total_extrusion') | float(0)
                }}
      - conditions:
          - condition: trigger
            id:
              - idle
              - complete
              - stopped
          - condition: numeric_state
            entity_id: number.diff_accumulated_spool_usage
            above: 0
        sequence:
          - action: script.update_spool_usage
            metadata: {}
            data:
              current_spool_id: input_number.current_spool_id
              current_extrusion: number.diff_accumulated_spool_usage
          - action: input_number.set_value
            metadata: {}
            target:
              entity_id: input_number.accumulated_spool_usage
            data:
              value: "{{ float(0) }}"
        alias: If it's no longer printing
mode: queued
max: 1000
```

### Automation: Auto Reset Spool ID

Resets the spool ID when filament loading/unloading is detected (prevents tracking usage against the wrong spool):

```yaml
alias: Auto Reset Spool ID
description: ""
triggers:
  - trigger: state
    entity_id:
      - sensor.centauri_carbon_current_status
    to:
      - loading_unloading
conditions: []
actions:
  - action: input_number.set_value
    metadata: {}
    target:
      entity_id: input_number.current_spool_id
    data:
      value: 0
mode: single
```

### Automation: Prompt User For Spool ID Before Printing

Pauses the print at the beginning if no spool ID is set:

```yaml
alias: Prompt User For Spool ID Before Printing
description: ""
triggers:
  - trigger: state
    entity_id:
      - sensor.centauri_carbon_print_status
    to:
      - printing
conditions:
  - condition: numeric_state
    entity_id: input_number.current_spool_id
    below: 1
actions:
  - action: button.press
    metadata: {}
    target:
      entity_id: button.centauri_carbon_pause_print
    data: {}
  - action: notify.mobile_app_XXX
    metadata: {}
    data:
      message: "3D Printer is starting a print, but the spool ID has not been set. Please set it before resuming the print."
mode: single
```

To make for a more complex message with actions, I recommend using this [Notification Blueprint](https://github.com/MB901/t-house-blueprints/blob/main/notifications.yaml). With it you can allow the user perform an action right from the message.

### Automation: Resume Printing on Spool ID Change

Automatically resumes the print once the spool ID is set:

```yaml
alias: Resume Printing on Spool ID Change
description: ""
triggers:
  - trigger: state
    entity_id:
      - input_number.current_spool_id
conditions:
  - condition: state
    entity_id: sensor.centauri_carbon_print_status
    state:
      - paused
actions:
  - action: button.press
    metadata: {}
    target:
      entity_id: button.centauri_carbon_resume_print
    data: {}
mode: single
```

---

## Dashboard Display

A nice way to list your available spools (requires the [auto-entities](https://github.com/thomasloven/lovelace-auto-entities) and the [entity-progress-card](https://github.com/francois-le-ko4la/lovelace-entity-progress-card/)):

```yaml
type: custom:auto-entities
filter:
  include:
    - integration: "*spoolman*"
      sort:
        method: attribute
        attribute: remaining_weight
        numeric: true
        reverse: false
      attributes:
        archived: false
      options:
        type: custom:entity-progress-card-template
        color: "#{{ state_attr(entity, 'filament_color_hex') }}"
        icon: mdi:printer-3d-nozzle
        bar_effect: gradient
        bar_position: bottom
        percent: "{{ 100 - state_attr(entity, 'used_percentage') | float(0) }}"
        badge_icon: >
          {% if state_attr(entity, 'id') ==
          states('input_number.current_spool_id')|int %}
            mdi:check-circle
          {% endif %}
        badge_color: >
          {% if state_attr(entity, 'id') ==
          states('input_number.current_spool_id')|int %}
            green
          {% else %}
            default_color
          {% endif %}
        name: "{{ state_attr(entity, 'filament_name') or 'Unknown Spool' }}"
        secondary: |
          {% set location = state_attr(entity, 'location') %} {% if location %}
            {{ (state_attr(entity, 'remaining_weight') | float)  | round(2) }} g ({{ location }})
          {% else %}
            {{ (state_attr(entity, 'remaining_weight') | float)  | round(2) }} g
          {% endif %}
        custom_theme:
          - min: 0
            max: 10
            bar_color: red
          - min: 10
            max: 25
            bar_color: yellow
          - min: 25
            max: 100
            bar_color: var(--state-icon-color)
        tap_action:
          action: more-info
sort:
  method: attribute
  attribute: filament_name
  ignore_case: true
  reverse: false
card:
  type: grid
  columns: 1
  square: false
card_param: cards
```
- Preview:
<img width="583" height="350" alt="image" src="https://github.com/user-attachments/assets/1a1f181b-2eaf-49f8-8fb1-375943306fae" />

* For more examples / ideas checkout [Display Example](https://github.com/Disane87/spoolman-homeassistant?tab=readme-ov-file#spool-display-example)
