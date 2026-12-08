---
name: code-review
description: Reviews source code for bugs, security issues and maintainability problems and reports prioritized, line-specific findings. Use when the user asks to review code, inspect a project for bugs, or audit a module.
license: Apache-2.0
metadata:
  author: amadeus-ai
---

# Code Review

## Gather
1. Locate the code: `fs_list_directory` / `fs_search_files` for files in the workspace, `search_codebase` for Amadeus's own source.
2. Read the most relevant files with `fs_read_file` (entry points and the code the user named first). Make at most 5 tool calls; say which files you did not read.

## Look for, in this order
1. **Correctness**: wrong conditions, off-by-one, unhandled None/empty input, exceptions swallowed, resource leaks, race conditions in async code.
2. **Security**: injection (SQL, shell, path traversal), secrets in code, unsafe deserialization, missing authorization checks, SSRF.
3. **Reliability**: missing timeouts, retries without backoff, unbounded memory growth.
4. **Maintainability**: duplicated logic, misleading names, dead code (only when it hides a bug or costs real effort).

## Report
For each finding: `[severity] file:line — what is wrong — concrete failure scenario — suggested fix`.
Severity: critical / high / medium / low. Sort by severity. Report only findings you can point to in code you read; label guesses as "needs verification". End with a one-line overall assessment. Do not pad with style nits.
