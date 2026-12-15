# The Make the Grade ADL

One system, described across the intersections of the book, one file per intersection. Every
file declares the namespace `MtgNS`, and every file but the dynamic-quantum file names the
system `Make the Grade AS mtg`. The structure, data-ownership and static-quantum files each
declare the two domains and the eight services; the others name only what their asserts need,
with the same names, so an agent can read the files together or any one of them alongside the
structure file.

| File | Intersection | What it declares | What a fitness function checks |
|---|---|---|---|
| `structure/mtg-domain-services.adl` | Implementation | the two domains, eight services, their components, the directories they map to | class containment, no class shared between services, component dependencies (ArchUnit) |
| `data/mtg-data-ownership.adl` | Data | two databases, one cache, which services may touch each | configured and observed database access per service; who writes and reads the cache |
| `data/mtg-answer-consistency.adl` | Data | the no-answer-lost rule | once the broker drains, every accepted answer is written with its grade; one row per student, test and question holds the latest answer; every grade matches the cache's key |
| `integration/mtg-static-quantum.adl` | System integration, static coupling | the two quanta, what sits in each, a broker and a gateway per quantum, the communication on every edge | no undeclared coupling between quanta, no shared library, only the declared edges cross between the quanta |
| `integration/mtg-dynamic-quantum.adl` | System integration, dynamic coupling | the two sagas, their coordination and consistency | observed communication matches the declarations; the durable-write-before-next-question rule |
| `integration/mtg-contracts.adl` | System integration, contract coupling | the four contracts and the abstraction class of each channel | every channel declared; messages carry a contract version; no shared-database or shared-library channel; the QCA input to the NDQMS measurement |
| `engineering/mtg-metrics.adl` | Engineering practices | cyclomatic complexity, distance from the main sequence, duplication across services | the limits per method, per component, per service |
| `infrastructure/mtg-capabilities.adl` | Infrastructure | the exercise's scale constants, scalability, responsiveness, elasticity | queue depth, scale-out of the Auto Grader, connection limits and waits on the Student Answers Database |

## Where each form comes from

The dialect follows the book, so the chapter can quote these files without translation:

- the domain-service form: the implementation chapter's high-level domain-service ADL and the
  survey microservices ADL (`DEFINE SERVICE ... AS`, components inside services, class
  containment and dependency asserts)
- the quantum form: `Sysops-Squad-d-static.adl` (`DEFINE QUANTUM`, `WITHIN`, `DEFINE
  COMMUNICATION ... AS asynchronous`) and `domain-broker.adl` (`DEFINE BROKER`)
- the saga form: `sysops-squad-d-quantum.adl` (`DEFINE SAGA`, `COORDINATION`, `CONSISTENCY`)
- the cache form: `SS-temporal-agents.adl` (`DEFINE CACHE`)
- the contract form: `eng-deployment-cadence.adl` and `SS-contract-agents.adl` (`DEFINE
  CONTRACT ... BETWEEN ... AS NAME-VALUE-PAIRS including {...}`), with the contract abstraction
  capability the Sysops Squad D sandbox added for the NDQMS measurement
- the metrics form: `eng-cc.adl`, `eng-main-seq.adl` and `eng-MTG-separate-repos.adl`
  (`DEFINE CONST`, `FOREACH ... DO ... END`)
- the capability form: `serviceB-cap.adl` and the sandbox's responsiveness ADLs (`TYPE
  operational`, `DEFINE CAPABILITY ... FOR`)
- the dynamic queue form: `dyn-queue.adl` (`DEFINE CAPABILITY dynamically-scale-up`)

One directive is not in the book: `DEFINE GATEWAY`. The two gateways on the architecture
diagram are nginx front ends that serve each quantum's UI and forward its API calls, not
services with their own logic, and each sits inside its own quantum: the Admin Gateway's
report forward reaches Reporting within the Administration Quantum. The static coupling they
create needs a name in the ADL, so it has one.

## Decisions recorded here

- **Two quanta.** The Administration Quantum owns both databases, the Test Database and the
  Student Answers Database, and holds the Admin Gateway, Admin Sign-in, Test Administration,
  Reporting and the Answer Recorder: the gateway's routes and the shared answers database are
  coupling points. The Testing Quantum holds the Testing Gateway, Student Sign-in, the Test
  Publisher, the Test Taker, the Auto Grader and the cache. The Answer Recorder belongs to the
  Testing domain but sits in the Administration Quantum with the database it writes.
- **A broker per quantum.** Following the domain-broker pattern, each quantum owns its broker:
  the Administration Broker carries `scheduled-test`, and the Testing Broker carries
  `student-answer` and `graded-answer`. Each quantum publishes only to its own broker; the
  quanta meet only where a consumer reads the other quantum's broker (the Test Publisher reads
  `scheduled-test`, the Answer Recorder reads `graded-answer`), both asynchronous. The Admin
  Gateway's forward to Reporting runs inside the Administration Quantum, so no synchronous call
  crosses between the quanta. The Testing Quantum is temporally coupled to the Administration
  Quantum: the Test Taker serves a test only once the cache holds it.
- **Contracts are versioned events with published schemas.** Each event contract is an AsyncAPI
  schema in the app repository, which serves as the schema registry, and the build fails on a
  change that breaks an existing consumer. That is what the highest abstraction class on the
  QCA scale requires, and the fitness functions verify it on every message.
- **The constants** in `infrastructure/mtg-capabilities.adl` are the exercise's values (100
  students, 10 connections), with a queue-depth threshold of 100 and a p95 of 200 ms.
- **The gate** is the book's: no quantum's NDQMS above 0.5 and the mean at most 0.3, beside
  the contracts manifest's hard rule that no quantum publishes a shared-database channel.
