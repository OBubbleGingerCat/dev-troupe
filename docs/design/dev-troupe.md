---
schema: dev-troupe.design-spec/v1
spec_id: dev-troupe
---

# dev-troupe

## Context

持续使用命令行 Agent 开发软件时，人类往往需要在需求对齐、任务拆解、编码、审查、合入和异常处理之间反复切换。单个 Agent 会话不适合长期保存可靠状态，也难以同时承载多个项目和多个并行开发步骤。

dev-troupe 是一个长期运行的开发 Production。人类只与外部 CLI Agent 协作完成 Design Spec；外部 Agent 通过 MCP 把已经定稿的 Spec 提交给 dev-troupe。dev-troupe 在每个 Project 内维护一个 Project Manager、一个项目级执行图和按需创建的 Step Group，持续推进实现、Review、合入和阶段性 Pull Request 交付。

Project 中当前有效的全部 Design Spec 共同定义产品意图，并且是产品设计的唯一事实来源。执行图、Actor 输出、Review、测试结果、Git commit 和 Pull Request 都是围绕 Spec 产生的执行信息，不能反向修改或替代 Spec。

## Goals

- 通过 MCP 接受 Git 中已经定稿的 Design Spec，并自动建立或更新对应 Project。
- 由每个 Project 唯一的 Project Manager 把持续到达的 Spec 转化为一份支持多根和并行执行的 DAG。
- 以 Step 为最小实现粒度，为每个可执行 Step 创建独立、可释放的 Step Group。
- 在 Step Group 内完成 Builder 与 Reviewer 的实现、Review 和修正闭环。
- 由 Project Manager 串行合入通过 Review 的 Step candidate，并维护唯一 project development frontier。
- 允许 Project Manager 在 DAG 中设置 PR checkpoint，并在 checkpoint 就绪时提交阶段性 Pull Request。
- 使用 SQLite 保存 Project 级运行状态，使排队、并发、重启和外部 Agent 离线都不会丢失执行进度。
- 让外部 Agent 可以查询状态、控制执行，并处理真正需要补充产品决定的 Attention。

## Non-goals

- 本版不支持一个 Project 跨多个 repository。
- 本版不保证不同 Git repository 地址别名之间的去重。
- 本版不自动审批、合并或关闭 Pull Request，也不负责 release、部署或生产环境操作。
- 本版不解决 stacked PR、跨 checkpoint rebase 或复杂分支管理；阶段性 PR 先采用可重复、可观察的简单交付方式。
- 本版不要求从 Git 历史重建全部数据库执行状态。

## Design

dev-troupe 运行一个长期存在的 Troupe Production 和单个 Scene。Scene 内包含一个确定性的 ProductionController；每个 Project 包含一个可恢复的 ProjectController 和一个逻辑上唯一的 Project Manager Actor；每个运行中的 Step 对应一个独立 Step Group，其中包含 StepController、Builder 和 Reviewer。

```text
Production / one Troupe Scene
├── ProductionController
├── Project A
│   ├── ProjectController
│   ├── Project Manager Actor
│   ├── SQLite ProjectState
│   ├── project development frontier
│   └── Step Groups
│       ├── StepController + Builder + Reviewer
│       └── StepController + Builder + Reviewer
└── Project B
    └── ...
```

Project 和 Step Group 是仅有的两层领域执行抽象。PR checkpoint 是 execution graph 中的控制节点，不创建新的 group，也不引入第三层执行容器。

端到端 flow 如下：

1. 外部 Agent 与人类共同编写并定稿 Design Spec，把它提交到目标 repository。
2. 外部 Agent 通过 MCP 提交 repository、commit OID 和 Spec ID；Production 从精确 Git tree 读取并校验 Spec。
3. 首份有效 Spec 创建 Project 和初始 development frontier；之后的 Spec 新增或修订进入同一 Project。
4. 每个有效 Spec 事件进入 Project 的持久 PM inbox，由 Project Manager 按顺序处理。
5. Project Manager 查询当前 Spec、执行图和 ProjectState，新增、保留、替代或取消 DAG 节点。
6. ProjectController 并行调度 ready Step，为每个 Step 建立独立 Step Group。
7. Builder 形成 candidate；StepController 独立运行 gate；Reviewer 逐项 Review。未通过时回到 Builder，直到全部 Acceptance Criteria 达成或 Actor 提出 ask。
8. accepted candidate 进入 PM inbox。Project Manager 在最新 frontier 上完成合入和普通冲突处理，ProjectController 独立验证后推进 frontier。
9. PR checkpoint 的全部依赖完成时，ProjectController 冻结当时的 frontier snapshot，并向 PM inbox 追加 checkpoint request。
10. Project Manager 准备阶段性 PR 内容；ProjectController 幂等地发布 checkpoint branch 和 Pull Request，随后 checkpoint 完成并解锁后继节点。
11. Spec 不足以回答的问题形成持久 Attention；外部 Agent 即使离线，也可在下一次连接时获取并通过修订 Spec 解决。
12. Production 重启后从 SQLite 与保留的 Git 对象恢复 Project、inbox、graph、Step execution、checkpoint 和 frontier。

Actor 负责需要理解语义的工作，Controller 负责可以机械执行或验证的状态、权限、调度和外部副作用。Actor 每次返回结构化 Effect；Controller 校验 Effect 与当前 request、generation 和 fence 后，才允许它改变持久状态。MVP 只固定 Controller 必须消费的领域字段，不把 Agent 的文件、Shell、Git、搜索、编辑和测试过程限制为一组专用工具。

## Global constraints

- 同一 Actor 的调用保持 FIFO；不同 Actor 和不同 Project 可以并发运行。
- Actor 不得直接 cue 另一个 Actor，所有跨 Actor 路由都必须返回 Controller。
- Actor session 可以丢失并重建，系统正确性不得依赖旧对话仍在内存中。
- Actor 输出、Git OID 和外部对象 locator 都是待验证声明，不能仅因通过输出 Schema 就成为可信事实。
- 只有 Controller 可以修改 SQLite 权威状态、canonical project frontier 和受保护的远端交付引用。
- 所有长期操作在 SQLite transaction 外执行；状态改变使用短 transaction 和幂等记录。
- 不同 Project 的状态、Git refs、workspace、Actor session、credential 和审计范围必须隔离。

## Feature `design-spec-contract`: Design Spec 契约

### Intent

提供一套简洁、Feature 中心且可由人类与外部 Agent 稳定编写的产品设计格式，使 Spec 本身足以表达产品意图。

### Design

Design Spec 是一个 Markdown 文件。文件以只包含 `schema` 和 `spec_id` 的 YAML frontmatter 开始，随后包含一个 H1 标题、四个固定全局章节和一个或多个 Feature。

全局章节依次为 `Context`、`Goals`、`Non-goals` 和 `Design`，可在首个 Feature 前增加 `Global constraints`。每个 Feature 使用 ``## Feature `<feature-id>`: <title>``，并包含 `Intent`、`Design` 和 `Requirements`；Feature 可以增加 `Constraints` 或 `Out of scope`。

一个 Feature 的稳定引用形式是 `<spec_id>#<feature_id>`。Acceptance Criteria 不属于 Spec，而由 Project Manager 为执行图中的 Step 生成。

以下 fenced code block 内的内容，不包含 code fence 本身，是 MCP Resource `dev-troupe://schemas/design-spec/v1/template` 的完整 payload：

```markdown
---
schema: dev-troupe.design-spec/v1
spec_id: <spec-id>
---

# <Design Spec title>

## Context

Describe the current situation, the problem or opportunity, the affected users or systems, and why this Spec is needed.

## Goals

- State one outcome this Spec must achieve.
- Add further goals as separate bullets, with one outcome per bullet.

## Non-goals

- State one nearby concern this Spec intentionally does not address.
- Add further exclusions as separate bullets, with one exclusion per bullet.

## Design

Describe the cross-Feature solution, principal domain concepts, ownership boundaries, shared interfaces, and end-to-end flows needed to understand the design as a whole.

## Global constraints

- State one constraint that applies to every Feature. Remove this optional section when no global constraint exists.

## Feature `<feature-id>`: <Feature title>

Use this block for one coherent product capability. Duplicate the entire block for each additional Feature.

### Intent

Explain the user or system capability this Feature provides and why it belongs as one coherent Feature.

### Design

Describe the Feature behavior, interactions, data ownership, important decisions, and edge cases without turning this section into an implementation task list.

### Requirements

- State one normative, independently understandable product requirement.
- Add further requirements as separate bullets, with one normative fact per bullet.

### Constraints

- State one constraint specific to this Feature. Remove this optional section when none applies.

### Out of scope

- State something specifically excluded from this Feature. Remove this optional section when none applies.
```

### Requirements

- Design Spec 必须声明 `schema: dev-troupe.design-spec/v1`。
- YAML frontmatter 必须只包含 `schema` 和 `spec_id`，不得包含 revision、predecessor 或运行时字段。
- Spec ID 和 Feature ID 必须是稳定的小写 kebab-case 标识。
- 文档必须按固定顺序包含四个全局章节，并至少包含一个 Feature。
- 每个 Feature 必须按固定顺序包含 `Intent`、`Design` 和 `Requirements`。
- Requirements 中每一项必须表达一个可独立理解的规范性事实。
- v1 不引入独立 scenarios、测试项章节或 Acceptance Criteria 章节。
- Spec 的精确 Git blob 内容必须是产品设计版本，不得依赖表外 revision 解释。
- Spec 路径必须由 Spec ID 唯一推导为 `docs/design/<spec_id>.md`。
- dev-troupe 必须通过 MCP Resource 提供同源 authoring guide 和上述模板。

## Feature `project-submission-and-runtime`: Project 建立与 Spec 提交

### Intent

从可精确复现的 Git Spec 自动建立持久 Project，并让后续 Spec 安全进入同一运行边界。

### Design

Project 是 Production 下最高层的持久领域实体。一个 Project 绑定一个 repository 地址、一个稳定 Project ID、一份逻辑隔离的 SQLite ProjectState、一个 execution graph、一个 canonical development frontier 和一个逻辑上唯一的 Project Manager。

MCP 提交只需要 repository、完整 commit OID、Spec ID 和可选的 expected current blob OID。Production 从 `docs/design/<spec-id>.md` 读取精确 blob，校验 Spec，并保留重现 source commit 所需的 Git 对象。完全相同的 repository 地址解析为同一个 Project；v1 不尝试识别 URL 别名。

首份有效 Spec 原子创建 Project，并以它所在的 source commit 作为使用 dev-troupe 开发的起点。该 commit 可以包含此前通过其他方式完成的代码。后续 Spec 的 source commit 只提供 Spec provenance，不自动移动 development frontier。

ProjectState 保存当前 Spec registry、统一 PM inbox、execution graph、frontier、Step execution、Review、checkpoint、Attention 和审计关联。Git 保存 Spec、candidate、frontier 和阶段性分支对应的对象本体。

### Requirements

- Project 只能由 repository 的首份有效 Spec 创建，不提供独立空 Project 创建流程。
- 提交请求必须使用不可变 commit OID，不接受 branch、tag、调用者工作区路径或 Spec 正文作为事实来源。
- 内容变化的 Spec 替换必须使用 current blob OID 做 compare-and-swap；相同 blob 的重复提交必须幂等成功。
- Spec registry 更新和对应 PM request 入队必须在同一个 SQLite transaction 中完成。
- Project 创建后不得因 inbox 为空或某份 Spec 完成而自动终止。
- 一个 Production 必须可以同时运行多个彼此隔离的 Project。
- 每个 Project 必须只有一个当前 execution graph、一个 development frontier 和一个逻辑 Project Manager。

## Feature `project-manager-and-execution-graph`: Project Manager 与执行图

### Intent

由 Project Manager 把持续到达的 Spec 和执行反馈转化为一份可增量调整、支持并行开发并包含阶段性 PR checkpoint 的 Project DAG。

### Design

Project Manager 逐个处理 Project PM inbox。MVP 使用四类 request：

- `spec`：新增或修订的精确 Spec blob。
- `ask`：Builder 或 Reviewer 无法在当前 Step 边界内安全继续的问题。
- `integrate`：已经通过 Step Review、等待合入的 candidate。
- `checkpoint`：依赖已经完成、等待发布阶段性 Pull Request 的 PR checkpoint。

PM inbox 在 Project 内按持久顺序处理。它只串行化 Project Manager 的语义决策，不阻止不同 Step Group 并行实现。每次 activation 前，ProjectController 从 ProjectState 和精确 Git blob 生成该 request 对应的只读 snapshot；Project Manager 按需读取 snapshot，但不能直接访问或写入 SQLite 和 canonical refs。snapshot 即使被修改也不具有状态效力。

execution graph 是允许多个根节点的 DAG。MVP 只有两类节点：

- Step：包含工作说明、预期 repository 产物、Feature references、逐项 Acceptance Criteria 和 dependencies；ready 后创建 Step Group。
- PR checkpoint：包含阶段标题、阶段目标和 dependencies；ready 后冻结 frontier snapshot 并进入 PR 发布流程，不创建 Step Group。

dependency 可以指向任一节点类型。Step 只有在全部前置 Step 已 integrated、全部前置 checkpoint 已 submitted 后才 ready；checkpoint 使用相同规则判断 ready。这样 checkpoint 可以位于两个开发阶段之间，并真正阻止下一阶段在阶段性 PR 提交前启动。

Step 与 checkpoint definition 创建后不可原地修改。Spec 修订、ask 或 integration 问题需要改变既有计划时，Project Manager 保留仍然有效的节点，取消或 supersede 不再有效的未完成节点，并增加替代或修正节点。已经集成的 Step 和已经提交的 checkpoint 永远保留为历史。

Project Manager 必须为需要实现的 Spec 变化安排至少一个尚未提交的 PR checkpoint。一个 checkpoint 可以汇集多个 Spec 或 Feature，但必须通过 dependency 覆盖它所代表阶段的全部 Step。完全无关的工作可以拥有不同根节点并并行运行。

Project Manager 每次 activation 返回一个结构化 Action。MVP 允许：更新 graph、澄清 ask、提供 integration candidate、准备 checkpoint PR、请求外部 Attention，或确认无需改变。具体 JSON Schema 在实现时围绕 Controller 的确定性消费边界定义，不在产品 Spec 中逐字段展开。

### Requirements

- 每个 Project 必须且只能维护一份当前 DAG，但 DAG 可以有多个根节点。
- Project Manager 必须是唯一可以提出 graph 语义变更的 Actor。
- ProjectController 必须校验节点引用、dependency 完整性、无环性和当前 graph fence 后再原子应用 graph Action。
- Step definition 必须包含一项边界清晰的工作、预期产物、Feature references、Acceptance Criteria 和 dependencies。
- Acceptance Criteria 必须可以由 Reviewer 对精确 candidate 逐项判断，且不得修改或扩张 Spec 产品意图。
- PR checkpoint 必须包含清晰的阶段标题、目标和 dependencies，不得承载实现工作。
- 每项需要代码变化的有效 Spec 工作都必须存在至少一个尚未提交的 PR checkpoint，并且这些工作的 Step 必须位于该 checkpoint 的 dependency closure 中。
- Project Manager 不得为了重新规划而丢弃仍然有效的运行成果。
- Project Manager 不得仅因偏好或轻微实现差异高频修改 graph；没有阻塞、Spec 变化或明确收益时应保留现有节点。
- Actor 输出只是 Action 提案；ProjectController 必须重新校验 request、generation、fence、Git 对象和当前状态。

## Feature `step-group-execution`: Step Group 执行闭环

### Intent

用生命周期受限、上下文隔离的 Step Group 完成一个 Step 的实现与独立 Review，只向 Project 层交付经过逐项验证的 candidate。

### Design

ProjectController 为每个 ready Step 创建一个 Step Group。StepController 从 ProjectState 冻结 Step definition、相关 Spec Feature、Acceptance Criteria、当时的 development frontier、已有澄清和 Review 表，并为该 Step Group 准备独立 workspace。Builder 与 Reviewer 使用同一 candidate worktree；Reviewer 不得留下修改，StepController 在每次 Review 后独立检查 HEAD 和 worktree clean 状态。

Builder 负责理解 Step、实现代码、补充测试、形成普通 Git commit，并为预期产物和每项 Acceptance Criteria 提供可定位证据。Builder 可以使用环境允许的通用开发工具；返回的 candidate OID 只是 locator，必须由 StepController 验证。candidate 相对本轮 build base 的全部变更路径必须由 Step 声明的 artifact path 覆盖；临时计划、scratch 文件和其他 Step 的产物不得进入 candidate。

StepController 在精确 candidate 上独立运行 Project 配置的 build、lint 和测试 gate。gate 通过后 Reviewer 才开始工作。Reviewer 在一次性 inspection workspace 中检查同一个 candidate，可以运行命令或做临时实验，但不能发布修改。

Reviewer 对每项 Acceptance Criteria 返回 accepted 或 rejected，并维护共享 Review finding 表。Builder 可以把 finding 标为 resolved；若意见明显超出 Step、Feature 或 Acceptance Criteria，也可以标为 pushback。Reviewer 可以关闭、重新打开、澄清或撤回 finding。除 closed 和 withdrawn 外的 finding 都阻止 candidate 被接受。

未通过 Review 时，同一个 Step Group 回到 Builder，继续 candidate -> gate -> review 循环。Builder 或 Reviewer 如果缺少产品或计划层决定，可以提出 ask；StepController 暂停该 Step 并把 ask 加入 PM inbox。普通实现失败、Review rejection 和 pushback 不形成 ask。

### Requirements

- 每个运行中的 Step 必须拥有独立 Step Group、workspace、execution generation 和 fence。
- Builder 与 Reviewer 必须是职责分离的 Actor，并由确定性 StepController 协调。
- Builder 和 Reviewer 不得读取 ProjectState、其他 Step Group 的 workspace 或未集成 candidate。
- dev-troupe 不得要求 Builder 或 Reviewer 只能使用固定的专用开发工具。
- StepController 必须验证 candidate 来源、Git ancestry、workspace 完整性、非空变更、全部 changed paths 均落在 expected artifacts 内，以及 execution fence。
- Project gate 必须由 StepController 在精确 candidate 上独立执行，不得信任 Builder 自报的测试结果。
- Reviewer 必须逐项判断全部 Acceptance Criteria，不得返回整体 approved 代替逐项结果。
- Builder 必须可以对不合理或超范围 finding 执行 pushback；Reviewer 必须选择澄清后重新打开或撤回。
- candidate 只有在 gate 通过、预期产物存在、全部 Acceptance Criteria accepted 且 findings 均 closed 或 withdrawn 时才能 accepted。
- accepted candidate 必须原子形成唯一 `integrate` request。
- Step integrated、取消或被新 generation supersede 后，Step Group 必须释放，但 Git 产物、Review 和审计记录必须保留。

## Feature `integration-and-pr-checkpoints`: 合入与阶段性 Pull Request

### Intent

在保持 Step 并行开发的同时，串行维护可验证的 Project 代码前沿，并通过 PR checkpoint 产出可供人类查看的阶段性成果。

### Design

accepted Step candidate 进入 Project Manager 的串行 integration 流程。Project Manager 每次从最新 development frontier 建立 integration workspace，合入 candidate、解决普通冲突、完成必要连接调整并运行测试自审。integration 不再增加另一个 Reviewer，因为 Step candidate 已经过独立 Review；Project Manager 使用系统可用的最高能力模型配置。

Project Manager 只返回 integration candidate。ProjectController 重新验证 candidate 来源、Step fence 和 Git graph，在精确 integration candidate 上独立运行最终 gate，然后通过 compare-and-swap 推进 canonical development frontier。只有 frontier 更新成功，Step 才进入 integrated，后继节点才可以就绪。

PR checkpoint 的所有 dependencies 完成时，ProjectController 在同一个持久状态边界冻结当前 frontier OID，并创建唯一 checkpoint request。这个 snapshot 是 Project 级阶段快照，因此可能包含当时已经合入的其他独立工作；dependency 定义 checkpoint 最早何时可以发生，而不是从共享 frontier 中裁剪文件集合。

Project Manager 处理 checkpoint request 时，基于冻结 snapshot、关联 Spec/Feature/Step 和 checkpoint definition 生成 PR 标题与正文。ProjectController 原子保存 publication intent 后即可完成这次 PM request；远端发布由可恢复的 Controller task 执行，因此 provider 暂时不可用不会阻塞后续无关 PM request。ProjectController 负责以下外部副作用：

1. 使用由 Project ID 和 checkpoint ID 确定性生成的远端 branch 名称，把冻结 snapshot 推送到 repository。
2. 通过与 repository host 匹配的 PullRequestPublisher 创建或查找同一个 PR。
3. 把 PR ID、URL、base branch、head branch 和 snapshot OID 持久化。
4. 只有远端 PR 已存在且 head 指向预期 snapshot 时，才把 checkpoint 标记为 submitted。

MVP 以 repository 的默认分支作为 PR base，并把 `submitted` 作为 checkpoint 完成条件，不等待 PR 被审批或合并。后续 checkpoint 可以继续提交；如果较早 PR 尚未合并，后续 PR 可能包含累计变化。发布失败只阻塞依赖该 checkpoint 的后继节点，其他独立工作继续运行。MVP 可以只实现一个 PullRequestPublisher，例如 GitHub，其他 provider 后续再增加。

### Requirements

- 只有 Project Manager 可以决定 Step candidate 如何合入当前 frontier 以及普通冲突如何解决。
- Project Manager 不得在 integration 中改变 Spec、弱化 Acceptance Criteria 或删除为其提供保护的测试。
- ProjectController 必须独立验证 integration candidate 并运行最终 gate，Project Manager 自报检查不得具有发布效力。
- 只有 ProjectController 可以 compare-and-swap 更新 canonical development frontier。
- PR checkpoint 必须在其 dependencies 全部完成后只冻结一次精确 frontier snapshot。
- checkpoint snapshot、request、publication intent 和状态必须持久且可幂等恢复。
- 有效 checkpoint Action 必须先持久化 publication intent，再结束对应 PM request；远端发布重试不得占用 Project Manager。
- Pull Request 的远端 branch 名称和幂等标识必须从稳定 Project 与 checkpoint identity 确定性产生。
- 重试 checkpoint 不得创建重复 branch 或重复 Pull Request。
- checkpoint 必须在 Pull Request 已存在且引用预期 snapshot 后才能进入 submitted。
- checkpoint 的后继节点必须在 submitted 后才能 ready，但不必等待 Pull Request merge。
- PR 发布失败必须保留 checkpoint 和可重试 intent，不得把失败伪装成已提交。
- PR credential 只能提供给执行远端副作用的受权组件，不得注入 Builder 或 Reviewer。

## Feature `durability-and-control`: 持久状态、控制与恢复

### Intent

让长期运行、并发和可能中断的开发流程在进程重启、Actor session 丢失和外部 Agent 离线时保持一致并可恢复。

### Design

每个 Project 在 SQLite 中维护逻辑隔离的 ProjectState。ProjectController 可以更新 Project 范围状态；StepController 只能更新所属 Step execution、Review、candidate、证据，并追加来源明确的 ask 或 integrate request；Project Manager 只有结构化只读查询能力；Builder 和 Reviewer 完全不能访问 ProjectState。

PM inbox 的 request 具有稳定 ID 和持久顺序。ProjectController 同一时刻只允许一个有效 PM activation，失败或重启时创建新 attempt，并用 generation 和 fence 拒绝迟到结果。Actor 调用、Git、测试、remote push 和 PR API 都在 transaction 外执行，并通过预先保存的 intent 与完成后的 compare-and-apply 保持幂等。

Project 或 Step 可以暂停、恢复、取消和重试。控制动作改变调度或 generation，不删除历史，不修改 Spec，也不回滚已经进入 frontier 的 Step。一个 Step 的失败或等待不得阻止 DAG 中无依赖关系的其他工作。

如果 SQLite 完整丢失，dev-troupe 不尝试仅从 Git 恢复先前 graph、Review 或 request ledger。外部 Agent 重新提交当前 Specs，Production 从仍能确认的代码前沿重新评估工作。

### Requirements

- ProjectState 必须持久保存恢复 inbox、graph、frontier、Step execution、Review、checkpoint 和 Attention 所需的权威状态。
- Controller 必须使用短 SQLite transaction，并在外部操作前后保存可恢复 intent 和结果。
- 重复 request、Effect、integration 或 checkpoint publication 不得产生重复领域结果或外部副作用。
- 迟到、失效或 fence 不匹配的 Actor 结果不得改变当前状态。
- 暂停和取消不得删除 Spec、Git 对象、Review、PR 或审计历史。
- Production 重启后必须能够创建新的 Actor session，并从当前持久状态继续工作。
- SQLite 备份与恢复必须承担执行进度耐久性；Git 不替代 ProjectState。

## Feature `external-control-plane`: MCP 控制面与 Attention

### Intent

让外部 CLI Agent 能够编写和提交 Spec、查询持续开发状态、控制执行，并在离线后可靠获取真正需要产品决定的问题。

### Design

dev-troupe 通过 MCP 提供 Design Spec authoring context、模板、预校验、正式提交、Project 查询、graph 与 Step 查询、checkpoint 与 PR 查询、执行控制、审计查询和 Attention Inbox。MCP handler 只调用 Controller 的领域能力，不直接 cue Actor，也不维护第二套状态。

Attention 是离线协作的权威通道。只有当前 Spec 无法回答的产品歧义、冲突或缺失决定可以形成 Attention。普通 Review rejection、pushback、merge conflict、测试失败、credential 错误和 provider 故障都不形成产品 Attention。

外部 Agent 在新会话中 check in 时可以读取全部有权限处理的未解决 Attention。读取记录不建立独占处理权；修订 Spec 只有在被 Project Manager 处理并明确解决原问题后，才能关闭 Attention。

### Requirements

- MCP 必须允许在 Project 尚不存在时获取 Design Spec authoring guide 和模板。
- 首份有效 Spec 提交必须返回 Project ID、Spec blob OID 和 development frontier。
- 外部 Agent 必须能够查询 Spec registry、PM inbox、execution graph、Step、Review、checkpoint、PR 和等待原因。
- 外部 Agent 必须能够暂停、恢复、取消和重试 Project 或 Step 范围的执行。
- 外部 Agent 不得通过 MCP 直接修改 graph、Acceptance Criteria、Review verdict、checkpoint 状态或 canonical refs。
- Attention 必须持久保存问题、相关 Spec/Feature、证据和需要的决定，并采用可重复读取的 at-least-once 交付。
- 外部 Agent 离线不得阻止与 Attention 无依赖关系的工作继续执行。

## Feature `security-and-observability`: 安全、隔离与可观测性

### Intent

在读取私有代码、运行不受信任的项目命令、调用模型和发布 Pull Request 时保护 Project 边界，并让每个状态与外部副作用都可以追踪。

### Design

所有 MCP 请求都经过身份认证和 repository 或 Project 范围授权。MVP 可以使用一个覆盖单个 Production 全部 Project 的静态 operator bearer token；需要不同 Project 权限主体时应部署独立 Production，后续再扩展细粒度授权。credential 和 secret 由 Production 管理，只在需要的执行边界注入，不进入 Design Spec、普通 Actor Cue、Effect 或日志正文。

Project Manager integration、Builder 和 Reviewer 使用职责隔离的 workspace。Actor 可以使用 Production policy 允许的通用开发工具，但不能直接写 SQLite、canonical frontier 或受保护远端引用。ProjectState 写入、frontier 更新和 PR 发布由相应 Controller 或受权 gateway 完成。

审计历史记录 Spec 提交、PM request 与 Action、graph mutation、Actor invocation、Effect 处置、Git revision、gate、Review、integration、checkpoint、PR publication、控制操作和 Attention。日志、指标和 trace 可以使用不同存储，但不能成为修改领域状态的旁路。

### Requirements

- 每次访问 repository、Project 状态或外部交付能力都必须执行对应范围授权。
- Builder 和 Reviewer 不得获得 ProjectState、remote push 或 Pull Request credential。
- Project Manager 不得通过 workspace 绕过 Controller 修改 canonical frontier 或直接完成不可审计的 PR 发布。
- 项目代码和 Actor 执行的命令必须视为不受信任输入，并运行在 Production 允许的隔离边界内。
- 每次权威状态变化和外部副作用必须产生带稳定关联 ID 的审计记录。
- Spec、Feature、Step、candidate、Review、frontier、checkpoint 和 Pull Request 必须能够相互追溯。
- secret 不得以明文进入 Actor prompt、Effect、证据、普通日志、指标或 trace。
