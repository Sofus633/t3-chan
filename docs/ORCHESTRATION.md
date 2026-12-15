# Multi-Agent Orchestration Workflow

`t3-chan` was packaged, audited, and extended using an **Orchestrator-Workers** architecture adapted from Anthropic's *Building Effective Agents* and OpenAI's *Agents SDK* multi-agent patterns:

1. **Orchestrator**: Decomposes goals into atomic milestones, enforces strict rollback-friendly Git commits, and gates every release on independent review checks.
2. **Codebase Auditor (`research`)**: Performs read-only inventory of host scripts, upstream licenses, hardcoded personal paths, and latent race conditions before any code is copied into the public repository.
3. **Builders (`self`)**: Implement modular, XDG-compliant components (`bin/`, `bubble/`, `install.sh`, `doctor.sh`, `control/`).
4. **Independent Reviewer**: Audits every milestone before `git push` for:
   - Zero PII / secret / personal-path leaks
   - Clean shell, Python, and C compilation (`bash -n`, `py_compile`, `cc -Wall -Wextra`)
   - Multi-distro portability and clean uninstall
   - Automated test suite verification (100% pass rate)
   - Safety & human-takeover invariants for desktop control
