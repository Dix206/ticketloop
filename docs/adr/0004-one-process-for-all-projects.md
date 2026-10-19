# ADR-0004: One supervisor process for all projects, registry on the server

## Status

Accepted · 2026-10-19

## Context

Two projects ran the same supervisor as copies on one server. The copies drifted; changes had
to be ported by hand. To share slots, the two processes coordinated through a versioned file
protocol (demand files, a shared lock), a contract that itself had to be kept identical in
both repos.

## Decision

- One supervisor process serves every registered project. A tick goes over all projects,
  decides per project, and allocates the server-wide slot pool in one place: in-flight work
  before new tickets across projects, the longer-waiting project first, new tickets round-robin.
- The **registry** is server configuration (`projects.d/<name>.yaml`: name, repo, token file,
  git identity, evidence repo, enabled), never part of any repo. Adding a project is adding a file.
- Each project brings its own bot token; every GitHub call of that project runs with it.
  Model credentials are shared on the server.
- A model rate limit pauses that provider/model for all projects.
- A project with an invalid configuration is paused alone; the others keep running.

## Consequences

- The file protocol between supervisors disappears; priorities across projects live in one
  function.
- A crash of the supervisor process affects all projects at once; it is restarted by systemd
  and, per ADR-0001, loses nothing.
- Per-project isolation is a matter of configuration and naming (units, containers, labels,
  directories carry the project name), not of separate processes.
