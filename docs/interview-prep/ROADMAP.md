# Voice-Controlled AI Assistant for Windows · Technical interview roadmap

**13 phases · 90 learning modules · interview simulations**

Use [Start here](START-HERE.md) to begin or resume. This document sets the scope. The tutor teaches one small lesson at a time and waits for **NEXT**. Each numbered module can take several lessons.

The aim is to explain the product, trace a request, defend an engineering choice, reason about failures and discuss AI-assisted development honestly. The technologies and features below are investigation targets. Verify them before describing them as implemented. Adapt or skip inapplicable topics and add important discoveries to the relevant module.

## How to study each concept

Move from beginner intuition to technical internals, then the project's implementation, engineering trade-offs and interview follow-ups. Spread these 20 points across lessons as applicable.

| Stage | Coverage |
|---|---|
| Foundations | Introduction, prerequisites, real-world analogy, technical fundamentals |
| Execution | Internal steps, project evidence, runtime flow, design decisions |
| Engineering | Alternatives, trade-offs, failure scenarios, debugging |
| Evaluation | Security, performance, improvements, likely interview questions |
| Revision | Spoken answers, answered follow-ups, common mistakes, key takeaways |

Include the effect of removing a component. For important questions, develop short (20–30 seconds), standard (1–2 minutes) and deep (3–5 minutes) answers over time.

## Phase 1 — Complete project understanding

1. **Project introduction.** Begin with the product and problem. Later cover motivation, target users, use cases, comparable products and defensible differences.
2. **Feature inventory.** Identify each feature, its user experience, dependencies, limitations and failures. Separate working features from plans.
3. **Demonstration.** Follow startup, interaction, request processing, action, response and shutdown from the user's perspective.
4. **Evolution.** Use Git history to find milestones, removed features, architectural changes, important fixes and lessons.
5. **Interview introduction.** Develop 30-second, one-minute and two-minute introductions, a five-minute technical explanation, a ten-minute architecture discussion and a demonstration script.

## Phase 2 — Computer science fundamentals

6. **Operating systems.** Processes, threads, lifecycle, scheduling, context switching, memory, resource ownership, inter-process communication and Windows specifics.
7. **Concurrency and parallelism.** Synchronous and asynchronous work, event loops, threads, processes, races, deadlocks, locks, cancellation, timeouts and backpressure.
8. **Networking.** Clients, servers, localhost, IP addresses, ports, DNS, TCP, UDP, HTTP, HTTPS, TLS, WebSockets, connection lifecycle and latency.
9. **Data structures.** Find actual uses of lists, maps, sets, queues, stacks, trees, graphs, buffers, circular buffers and caches. Explain why each fits.
10. **Algorithms and complexity.** Time and space costs, searching, sorting, scheduling, queue processing, retries, caching and project-specific algorithms.
11. **Databases.** Relational and non-relational storage, SQL, SQLite where relevant, indexes, transactions, ACID, locking, persistence and consistency.
12. **Software design.** Object orientation, SOLID, DRY, KISS, YAGNI, separation of concerns, abstraction, encapsulation, modularity, dependency injection, coupling, cohesion and patterns.

## Phase 3 — Technology stack mastery

13. **Dependency audit.** Use manifests, lockfiles and build configuration. Record names, versions, purpose, internals, integrations, alternatives, drawbacks and removal impact.
14. **Python.** Execution model, interpreter, memory, garbage collection, global interpreter lock, typing, decorators, generators, context managers, exceptions and asynchronous execution.
15. **JavaScript and TypeScript.** Runtime, compilation, dynamic and static types, event loop, promises, closures, scope, hoisting, interfaces, narrowing and runtime validation.
16. **Frontend framework.** Identify the actual framework and explain rendering, components, state, lifecycle, hooks where relevant, events and unnecessary renders.
17. **Backend framework.** Trace routing, middleware, dependencies, validation, asynchronous handling, errors and server internals.
18. **Electron.** Chromium, Node.js, main and renderer processes, preload, inter-process communication, context isolation and desktop integration.
19. **Communication and validation.** JSON, serialization, deserialization, Pydantic, Zod, schema validation and cross-language contracts.
20. **Development tools.** Git, uv, pnpm, PowerShell, package managers, environments, bundlers, build tools, configuration and lockfiles.
21. **Remaining libraries.** Explain other meaningful dependencies, why they exist, whether they are essential and how they affect maintenance.

## Phase 4 — System architecture and design

22. **High-level architecture.** Map components, deployment, external services, trust boundaries and communication channels.
23. **Low-level design.** Map modules, classes, functions, interfaces, responsibilities, object relationships, dependencies and ownership.
24. **Application lifecycle.** Follow initialization order, configuration, services, readiness, operation, shutdown and cleanup.
25. **Data flows.** Trace user input, audio, screenshots, text, AI requests and responses, tools, events and persistent data.
26. **Communication architecture.** Follow messages between the UI, backend, Electron, extension and external services. Explain formats and connection management.
27. **State.** Identify application, session, conversation, execution and persistent state. Explain synchronization, recovery and state transitions.
28. **Architecture trade-offs.** Evaluate a separate backend, Python and TypeScript, desktop delivery, Electron, WebSockets and extension boundaries. Contrast with a hypothetical cloud design.

## Phase 5 — Backend engineering

For each module, identify entry points, callers, inputs, outputs, dependencies, execution order, edge cases, failures, performance costs and improvements.

29. **Backend structure.** Map directories to responsibilities and identify module boundaries.
30. **Initialization.** Trace service creation, readiness checks, startup failures and shutdown ownership.
31. **API lifecycle.** Trace endpoints from incoming requests through validation and processing to responses.
32. **WebSockets.** Explain handshake, message flow, ordering, disconnects, reconnects and pending work.
33. **Asynchronous tasks.** Explain scheduling, concurrent work, cancellation, partial failures and resource cleanup.
34. **Data models.** Trace external input through schema validation, transformation, defaults and rejection paths.
35. **Persistence.** Explain local storage, reads, writes, consistency, retention and failure handling.
36. **Configuration.** Explain environment settings, precedence, defaults, invalid values and safe handling.
37. **Observability.** Explain logs, traces, correlation, version information and what must stay private.
38. **Recovery.** Follow exceptions, retries, error reporting, user feedback and safe cleanup.

## Phase 6 — Frontend and desktop engineering

39. **Frontend architecture.** Trace entry points, module boundaries, dependencies and communication.
40. **UI rendering.** Explain components, events, rendering lifecycle and performance.
41. **State synchronization.** Trace UI updates, backend events, stale state and recovery.
42. **Electron processes.** Follow main, renderer and preload responsibilities and the messages crossing each boundary.
43. **Desktop windows.** Investigate the pill, transparency, always-on-top behavior, positioning, focus, shortcuts, mouse interaction, multiple monitors and DPI scaling.
44. **Frontend integration.** Trace one complete UI action through the backend and back to the screen.
45. **Browser extension.** Explain Manifest V3, service workers, content scripts, permissions, messaging, DOM interaction and lifecycle.
46. **User experience.** Examine responsiveness, progress indicators, accessibility, interruptions, errors, animations and desktop usability.

## Phase 7 — Artificial intelligence and Gemini

47. **AI fundamentals.** AI, machine learning, deep learning, neural networks, generative AI, language models, multimodality, training and inference.
48. **Language models.** Tokens, embeddings, transformers, attention, context windows, next-token prediction, temperature, top-K, top-P and hallucinations.
49. **Gemini capabilities.** Text, audio, vision, reasoning, tool calling, structured output, model selection and limitations. Separate documented behavior from unknown proprietary internals.
50. **Gemini integration.** Authentication, SDK, requests, responses, streaming, sessions, rate limits, quotas, errors and costs.
51. **Gemini Live.** Bidirectional audio, session lifecycle, turn detection, voice activity detection, interruptions, barge-in, recovery and latency.
52. **Audio engineering.** Sampling rate, bit depth, PCM, channels, frames, buffers, resampling, microphone capture, playback, echo, noise and synchronization.
53. **Computer vision.** Pixels, resolution, compression, PNG and JPEG, screenshot processing, coordinates, resizing, visual grounding, OCR and multimodal understanding.
54. **Prompt design.** System instructions, user prompts, context, examples, instruction hierarchy, templates, token efficiency and injection risks.
55. **Structured outputs and function calling.** Schemas, declarations, arguments, compatibility, validation, normalization, malformed output and deterministic execution.
56. **Memory and context.** Session and durable memory, conversation history, compression, overflow, retrieval, personalization, privacy and deletion.

## Phase 8 — AI agents and computer use

57. **Agent fundamentals.** Compare agents, chatbots and traditional automation. Explain autonomy, planning, observations, actions, feedback and goals.
58. **Execution lifecycle.** Compare the real implementation with request → intent → plan → tool → action → observation → verification → next step or completion.
59. **Tool architecture.** Registration, descriptions, selection, argument generation, validation, execution, results, failures and permissions.
60. **Computer Use.** Screen capture, visual grounding, element identification, coordinates, keyboard, mouse, scrolling, execution and verification.
61. **Browser automation.** Compare DOM and vision approaches. Trace extension integration, element selection, navigation, loading, dynamic state and verification.
62. **Planning.** Explain decomposition, execution, replanning, progress, recovery, stopping conditions and loop prevention.
63. **Specialized capabilities.** Investigate drawing and browser planners, quick reader, vision tools, desktop automation, memory, routines, screen awareness and context.
64. **Project-specific choices.** Investigate Gemini-only integration, the gemini-3.5-flash-lite pin for designated tools, model cascading restrictions, native Computer Use PNG, response schema sanitization, coordinate normalization, value clamping and list limits. Check the current rules and implementation before explaining their rationale.
65. **Agent limitations.** Hallucinated actions, incorrect coordinates, ambiguity, changing screens, tool selection, repetition, context loss, latency, false completion and human intervention.

## Phase 9 — Security and privacy

Classify protections as implemented, partial, absent or unverified. Explain what data leaves the device and when.

66. **Security architecture.** Trust boundaries, attack surface, least privilege, authentication, authorization, validation, defaults and defense in depth.
67. **Secrets.** Key lifecycle, environment settings, Windows DPAPI, encryption at rest, log sanitization and Git hygiene.
68. **AI security.** Direct and indirect prompt injection, untrusted sites and documents, tool misuse, excessive privilege, unintended actions and approvals.
69. **Capture privacy.** PrivacyShield, masking, personal and payment data, passwords, audio, screenshots and external transmission.
70. **Desktop and extension security.** Context isolation, sandboxing, Node integration, IPC validation, content security policies, permissions, origins and localhost.
71. **Stored data.** Retention, minimization, secure storage, deletion, logging, memory restrictions and consent.

## Phase 10 — Performance, debugging and reliability

72. **Performance.** CPU, memory, network, disk, rendering, screenshot processing, audio and idle resource use.
73. **Latency.** Break an interaction into capture, buffering, network, inference, tool execution, image processing and playback.
74. **Reliability.** Retries, exponential backoff, timeouts, recovery, graceful degradation, cancellation, idempotency, duplicates and cleanup.
75. **Debugging.** Logs, tracing, reproduction, isolation, root cause, asynchronous bugs, memory leaks and regression analysis.
76. **Failure scenarios.** Cover lost internet, model outages, quota exhaustion, microphone failure, backend crash, frozen UI, extension disconnect, wrong clicks, interruptions, simultaneous requests, changing screens and repeated actions. Explain actual and expected behavior, likely causes, diagnosis and improvements.
77. **Scale and cost.** Tokens, images, audio, caching, concurrent sessions, local versus cloud resource use and scaling to many users. Label measurements, sourced figures and hypothetical estimates clearly.

## Phase 11 — Testing, deployment and production engineering

78. **Testing fundamentals.** Unit, integration, end-to-end and regression tests, mocks, fixtures, isolation, coverage and determinism.
79. **Project suites.** Explain backend, frontend, desktop, browser and response validation tests. Cover each of the 11 protected Sol regressions and the behavior it guards.
80. **AI evaluation.** Non-determinism, success criteria, tool selection, grounding accuracy, mocked responses, safety, reliability and regression detection.
81. **Git and versioning.** Internals, branches, merges, conflicts, history, semantic versions, conventional commits, annotated tags, releases and rollback.
82. **Build and deployment.** Startup, development environment, dependencies, frontend builds, backend and Electron packaging, Windows distribution, updates and configuration.
83. **Production readiness.** CI/CD, monitoring, crash reports, release checks, security updates, upgrades, compatibility, incidents, maintenance and limitations.

## Phase 12 — Implementation walkthrough

84. **Repository inventory.** Cover meaningful source, configuration, tests and scripts. Record purpose, contents, dependents, dependencies, execution time, removal impact and interview relevance.
85. **Functions.** Trace important callers, callees, inputs, outputs, processing, state changes, errors, edge cases, complexity and possible improvements.
86. **Classes.** Explain responsibilities, attributes, methods, construction, lifetime, inheritance, composition, dependencies, design patterns and owned resources.
87. **Feature traces.** Follow each important feature through actual files and functions. For a voice action, investigate capture, processing, transmission, intent, tool selection, validation, execution, observation, success criteria, user response and return to idle.
88. **Engineering history.** Find evidence of bugs, regressions, redesigns, failed approaches, performance and compatibility issues, security improvements and lessons. Avoid attributing decisions to a person without evidence.
89. **Critical review.** Evaluate technical debt, duplication, coupling, complexity, bottlenecks, security, test gaps, scalability and maintenance. Give costs and benefits of each improvement.
90. **Redesign.** Explain requirements, technology choices, architecture, development order, minimum viable product, testing, security, deployment and future direction. Identify what to keep and why.

## Phase 13 — Interview simulations

Play both roles. Give the question, intent, concept being evaluated, a natural answer, supporting evidence, common mistakes and answered follow-ups. Start with a general interviewer, then rotate through junior and senior engineers, backend, frontend, full-stack, ML, generative AI, agent engineering, architecture, security, management, founder, hiring manager and skeptical interviewer perspectives.

### Question coverage over the full program

The original target is approximately 1,200 distinct questions, including those already covered in lessons. Give only a few at a time. Avoid repetition to meet a count.

| Area | Target | Area | Target |
|---|---:|---|---:|
| Introduction and motivation | 40 | Architecture and system design | 100 |
| Computer science | 80 | Python and backend | 100 |
| JavaScript, TypeScript and frontend | 80 | Electron and Windows | 70 |
| Networking and WebSockets | 70 | AI, language models and Gemini | 120 |
| Agents and Computer Use | 120 | Audio and vision | 60 |
| Security and privacy | 80 | Performance and scale | 60 |
| Testing and debugging | 60 | Implementation details | 80 |
| Behavioral and AI assistance | 40 | Unexpected challenges | 40 |

### Follow-up chains and challenging scenarios

- WebSockets — Why this transport? Could HTTP work? How does the handshake work? Where does TCP fit? What happens to ordering and pending work after a disconnect? How do duplicates, backpressure, scale and security affect the answer? What does this project actually do?
- Design — Explain the hardest problem, biggest weakness, next six months, model retirement, action verification, unintended actions, guarantees and limitations.
- Constraints — Explore hypothetical goals of halving latency, cutting costs by 80%, supporting a million users, offline operation, macOS or Linux support and enterprise readiness.
- Evaluation — Explain how to test a non-deterministic system, identify likely failures and compare the product with existing assistants.
- AI-assisted development — Discuss generated work, individual contributions, technology decisions, verification, incorrect suggestions, AI-introduced bugs, security, managing complexity, learning, independent maintenance and rebuilding without AI. Explain the value a human engineer brings. Leave personal claims unasserted when evidence is unavailable.

## Priorities and revision

- **P0 · Critical** — Introduction, architecture, execution, Gemini Live, agent and Computer Use flows, tools, WebSockets, async work, Electron, audio, screen understanding, security, failures, trade-offs, challenges and personal contribution.
- **P1 · High** — Frequent technical questions requiring advanced understanding.
- **P2 · Medium** — Common follow-ups requiring solid working knowledge.
- **P3 · Low** — Specialized implementation details.
- **P4 · Optional** — Uncommon theoretical extensions.

Adjust priorities after examining the project. The original 46-day estimate allocated 2, 3, 4, 3, 4, 3, 5, 4, 3, 3, 3, 4 and 5 days respectively. It is optional. **NEXT always controls the pace.**

An optional 160-minute study day combines 15 minutes of review, 35 of fundamentals, 40 of implementation, 20 of diagrams, 25 of interview answers, 15 of follow-ups and 10 of summary. When elapsed time is known, revisit concepts after 1, 3, 7, 14 and 30 days with a fresh analogy or scenario. Keep revision inside requested lessons.

## Reference material to build gradually

Use these 25 headings to organize notes as topics are covered. Do not create a batch of documents or lessons. Keep progress in chat unless asked to save notes.

| # | Reference | # | Reference |
|---:|---|---:|---|
| 1 | Project overview | 14 | Deployment |
| 2 | Technology stack | 15 | Repository encyclopedia |
| 3 | Computer science | 16 | Feature execution |
| 4 | Architecture | 17 | Engineering decisions |
| 5 | Backend | 18 | Bugs and challenges |
| 6 | Frontend | 19 | Limitations and improvements |
| 7 | Electron and Windows | 20 | Interview questions and answers |
| 8 | Gemini and language models | 21 | AI-assisted development |
| 9 | AI agents | 22 | Technical glossary |
| 10 | Audio and vision | 23 | Last-day revision |
| 11 | Security and privacy | 24 | Project presentation script |
| 12 | Performance | 25 | Progress tracker |
| 13 | Testing | | |

### Visual explanations to introduce when relevant

- System, frontend, backend, Electron processes and repository dependencies.
- Startup, shutdown, user request, WebSocket exchange and Gemini Live lifecycle.
- Voice processing, audio buffering, screenshot processing, agent loop and tool calling.
- Computer Use, browser automation, extension architecture, memory and database schema.
- Trust boundaries, privacy protections, error recovery, testing, deployment and proposed future architecture.

Explain the components, connections and decisions in each diagram. Clearly label proposed designs.

### Completion review

Check coverage of features, technologies, files, functions, classes, execution paths, communication, external services, AI integration, algorithms, data structures, trust boundaries, failures, tests and verifiable historical bugs. Include alternatives, limitations, scale, deployment, improvements, the presentation, answered follow-ups and honest contribution wording. Carry forward open and skipped topics. Explanation coverage alone cannot establish independent recall or live coding ability.
