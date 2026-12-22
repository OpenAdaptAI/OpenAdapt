---
license: cc-by-4.0
configs:
- config_name: events
  default: true
  data_files:
  - split: train
    path: events.parquet
---
# Restore poster.txt

Two synthetic events form one left click at (100, 128). The train split
streams the original events. One row in steps.parquet spans both events.
See [LICENSE-DATA](LICENSE-DATA) for attribution.
