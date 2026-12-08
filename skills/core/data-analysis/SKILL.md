---
name: data-analysis
description: Profiles and analyzes a CSV/TSV dataset (shape, types, missing values, summary statistics, correlations, outliers) and produces text-based charts. Use when the user asks to analyze a dataset or spreadsheet export, or to visualize data.
license: Apache-2.0
metadata:
  author: amadeus-ai
---

# Data Analysis

## Steps
1. Find and read the file with `fs_search_files` / `fs_read_file` (the reader returns the first ~5,000 characters; say so for larger files).
2. Compute with `execute_python_script`. The sandbox has the Python standard library only (`csv`, `statistics`, `collections`, `math`) and no network or files: paste the data into the script as a string literal and `print` the results.
3. Profile: rows × columns, column types, missing values per column, min/max/mean/median for numeric columns, top values for categorical ones.
4. Answer the user's actual question (trend, comparison, relationship). Use Pearson correlation for numeric pairs; flag outliers beyond 1.5×IQR.

## Visualizations
Render in the reply, not as image files:
- Bar chart: one line per category, `label | ██████ 42` (scale the longest bar to 30 blocks).
- Distribution: a 5-8 bin histogram in the same style.
- Comparisons: a Markdown table.

## Rules
- Report exact numbers from the script output; never estimate in your head.
- State caveats: sample size, missing data, truncated input, correlation ≠ causation.
