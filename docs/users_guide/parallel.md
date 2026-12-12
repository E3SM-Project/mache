(users-parallel)=

# Parallel execution with `mache.parallel`

`mache.parallel` provides a machine-aware interface for launching parallel
workloads based on each machine's config file.

## Typical downstream workflow

Downstream software (for example, Polaris software) can:

1. Load machine config with `MachineInfo`.
2. Build a parallel-system object with `get_parallel_system()`.
3. Query available resources (`cores`, `nodes`, `gpus`, `memory`, and
   `mpi_allowed`).
4. Build a machine-correct launcher command with `get_parallel_command()`.
5. Use the command for either generated job scripts or direct subprocess calls.

## Example: build a launcher command

```python
from mache import MachineInfo
from mache.parallel import get_parallel_system

machine_info = MachineInfo()
parallel_system = get_parallel_system(machine_info.config)

args = ["python", "-m", "your_package.run_task", "--case", "smoke"]
command = parallel_system.get_parallel_command(
    args=args,
    ntasks=4,
    cpus_per_task=2,
    gpus_per_task=0,
)

print(" ".join(command))
```

On a batch allocation, this returns an `srun`/`mpiexec`/`flux run` command
using the machine's configured launcher and resource flags. On login nodes for
`slurm`, `pbs` or `flux` systems, `get_parallel_system()` falls back to
`login`, where MPI is intentionally disabled.

For `flux` systems, a batch job or allocation is recognized by
`FLUX_ENCLOSING_ID`, which Flux sets inside `flux batch` and `flux alloc`.
`FLUX_JOB_ID` is not used: Flux sets it only for tasks a launcher starts, not
in the batch script itself. The node count is the size of the job's Flux
instance (`flux getattr size`), and node names come from
`flux hostlist local`. mache adds no binding flags to `flux run`, leaving
binding to the site; at LLNL the mpibind plugin binds tasks to cores and the
nearest GPUs by default.

For `slurm` systems, `get_parallel_system()` also falls back to `login` when
`SLURM_JOB_ID` is set but the allocation it names has already ended. `salloc`
does not kill its shell when the allocation is revoked, so that shell keeps the
variable and goes on claiming nodes it no longer has. mache asks the scheduler
and warns before falling back. If the scheduler cannot be reached at all, it
raises instead, rather than quietly demoting a real allocation to a login node.

The scheduler is only asked when nothing local can answer. A process running on
one of the allocation's own nodes -- a batch script and anything it launches --
is proof that the allocation is live, because Slurm kills a job's processes
before it releases its nodes. mache recognizes that case from `SLURMD_NODENAME`
and `SLURM_JOB_NODELIST` and issues no query at all. This matters to callers
that run many short-lived processes inside one allocation, since a query per
process is a rate that sites ask jobs to stay well under.

## GPU-per-task flags

When `gpus_per_task > 0` is passed to `get_parallel_command()`:

- `slurm` systems add `--gpus-per-task <N>` by default. This can be overridden
    with `gpus_per_task_flag` in the machine's `[parallel]` config.
- `pbs` systems require a machine-specific `gpus_per_task_flag` to be set in
    config before a GPU-per-task argument is added.
- `flux` systems add `-g <N>`.

On a machine with GPUs (`gpus_per_node > 0`), `max_mpi_tasks_per_node` is
normally one task per GPU, and it caps only the launches that use GPUs: a
`gpus_per_task` above zero, or a placement with GPUs. A launch that uses no
GPUs may put up to `cores_per_node` tasks on a node, and is given no
`gpu_bind`, nor any `cpu_bind` or `mem_bind` that names specific cores or
devices, since those describe one task per GPU. Binding policies such as
`cores` or `threads` still apply. On a machine without GPUs,
`max_mpi_tasks_per_node` caps every launch.

A GPU build's environment usually turns on GPU-aware MPI, which tools built
without it, such as `mbtempest`, cannot start under. `cpu_only_launch_env`, a
comma-separated list of `NAME=value`, is the environment a launch without GPUs
gets on a machine with GPUs: for example `MPICH_GPU_SUPPORT_ENABLED=0` for
Cray MPICH, or `MPIR_CVAR_ENABLE_GPU=0` for MPICH on Aurora. It is set by
`env NAME=value` in front of the command, because on Frontier
`srun --export=ALL,NAME=value` did not override a value the caller's
environment already had. A placed launch without GPUs on a PBS machine also
no longer sets `gpu_visible_devices_var`, since an empty `ZE_AFFINITY_MASK`
broke MPICH's GPU setup on Aurora.

## Hyperthreading

`mache.parallel` does not currently have a dedicated
`hyperthreading = true/false` switch. Instead, hyperthreading behavior is
controlled through the machine's `[parallel]` config and the resource values
passed to `get_parallel_command()`. The most important config knobs are
`cores_per_node`, `max_mpi_tasks_per_node`, `cpu_bind`, and any
launcher-specific arguments included in `parallel_executable`.

The default convention in mache's machine configs is to describe CPU resources
in terms of physical cores, not hardware threads. For E3SM itself, and for
most downstream software, this means:

- `cores_per_node` should usually be the number of physical CPU cores per node
- `max_mpi_tasks_per_node` should usually reflect the intended non-hyperthreaded
    MPI rank count per node
- `cpu_bind = cores` is often a good default when the launcher and machine
    topology support it, but some systems such as Frontier prefer
    `cpu_bind = threads`
- `cpus_per_task` should usually be sized assuming physical cores

This is why several shipped machine configs explicitly document
`cores_per_node` as the count "without hyperthreading".

If a downstream application wants to take advantage of hyperthreading, it
should opt in by overriding the relevant parallel config values for that use
case. In practice, that usually means switching from physical-core counts to
hardware-thread counts and adjusting binding accordingly. For example, on a
machine with 64 physical cores and 2 hardware threads per core:

```ini
[parallel]
cores_per_node = 128
max_mpi_tasks_per_node = 128
cpu_bind = threads
```

Then, calls to `get_parallel_command()` should use `cpus_per_task` and
`ntasks` values that match that threaded layout.

The important point is that hyperthreading is opt-in. Mache's default machine
configs should generally preserve the physical-core layout that is appropriate
for E3SM and most downstream tools, while still allowing downstream users to
provide a config override when they intentionally want thread-level placement.

## Using this in generated job scripts

A common pattern is to generate scheduler directives separately, then use
`mache.parallel` only for launch lines. For example:

- Use `MachineInfo.get_account_defaults()` to populate account/partition/QOS.
- Use `MachineInfo.get_queue_specs()`, `MachineInfo.get_partition_specs()` or
    `MachineInfo.get_qos_specs()` for optional scheduler-target policy
    metadata (`min_nodes`, `max_nodes`, `max_wallclock`,
    `max_wallclock_bins`) when available.
- Render scheduler headers (`#SBATCH`, `#PBS` or `#flux:`) in your template
    logic. On Flux, always set the bank (`-B <bank>`) from the machine's
    `account`, since leaving it out charges the user's default bank.
- Use `get_parallel_command()` to build the executable line.

This keeps scheduler policy in your tool while reusing machine-specific launch
behavior from `mache`.

## Slurm distribution options

For `slurm` systems, mache supports two ways to control `srun -m`:

- `distribution = <value>` passes a raw Slurm distribution string directly as
    `-m <value>`, for example `block:cyclic` or `block:block`
- `placement = <value>` preserves mache's legacy behavior and expands to
    `-m <value>=<tasks>`, for example `plane=56`, where `<tasks>` is the most
    tasks the launch may put on a node (see above for launches without GPUs on
    a machine with GPUs)

If both are present, `distribution` takes precedence. Prefer `distribution`
for machines whose documented Slurm usage relies on explicit values like
`block:cyclic` rather than the older `plane=<tasks>` form.

```{note}
The `placement` config option here is the Slurm task distribution and is
unrelated to the `placement` argument to `get_parallel_command()` described in
{ref}`users-parallel-placement`. Passing that argument drops this config
option from the command.
```

## Ending a step when a task crashes

On `slurm` systems whose launcher is `srun`, mache adds `--kill-on-bad-exit`
to every command, so a task that dies abnormally ends the whole job step. A
task killed by a signal (a segfault, or glibc aborting on heap corruption)
never reaches `MPI_Abort`, and without the flag the other tasks can wait for
it until the job's wall-clock limit on sites that set `KillOnBadExit=0`, such
as Chrysalis.

The flag is not repeated if `parallel_executable` already has `-K` or
`--kill-on-bad-exit`. A machine can turn it off with
`kill_on_bad_exit = False` in its `[parallel]` section.

## Selecting scheduler options by node count

`mache.parallel` also provides helpers for selecting queue/partition/QOS from
machine metadata:

- `ParallelSystem.get_scheduler_target(config, target_type, nodes)` selects
    one of `queue`, `partition`, or `qos`.
- `ParallelSystem.resolve_submission(config, nodes, target_type,
    min_nodes_allowed=None, requested=None, desired_wall_time=None)` returns a
    `SubmissionResolution` with fields `target`, `requested_nodes`,
    `effective_nodes`, `adjustment` (`exact`, `decrease`, or `increase`),
    `honored`, and `reason`.
- `SlurmSystem.resolve_slurm_options(config, nodes, min_nodes_allowed=None,
    partition=None, qos=None, constraint=None, desired_wall_time=None,
    scheduler_target=None)` returns a `SlurmOptions` object with fields
    `partition`, `qos`, `constraint`, `gpus_per_node`, `max_wallclock`,
    `effective_nodes`, `wall_time`, `honored`, and `reason`.
- `PbsSystem.resolve_pbs_options(config, nodes, min_nodes_allowed=None,
    queue=None, constraint=None, desired_wall_time=None,
    scheduler_target=None)` returns a `PbsOptions` object with fields `queue`,
    `constraint`, `gpus_per_node`, `max_wallclock`, `filesystems`,
    `effective_nodes`, `wall_time`, `honored`, and `reason`.
- `FluxSystem.resolve_flux_options(config, nodes, min_nodes_allowed=None,
    queue=None, desired_wall_time=None, scheduler_target=None)` returns a
    `FluxOptions` object with fields `queue`, `bank`, `gpus_per_node`,
    `max_wallclock`, `effective_nodes`, `wall_time`, `honored`, and `reason`.
    `bank` is the machine's `[parallel] account`.

For invalid gaps between scheduler ranges, node count is adjusted to the
nearest valid value, preferring lower adjustments when feasible. If
`min_nodes_allowed` disallows lower adjustments, resolution moves to the next
valid higher range. If no feasible target exists, these functions raise
`ValueError`.

```{note}
`SlurmSystem.get_slurm_options()` and `PbsSystem.get_pbs_options()` return the
same values as tuples. They are deprecated as of v3.11.0 in favor of
`resolve_slurm_options()` and `resolve_pbs_options()`, which can be extended
with new fields without breaking positional unpacking.
```

## Requesting a specific queue, partition or QOS

Callers that want a particular scheduler target -- for example a test suite
that should run in the `debug` QOS -- can ask for one directly instead of
rewriting the machine's config:

```python
from mache import MachineInfo
from mache.parallel.slurm import SlurmSystem

config = MachineInfo(machine="pm-cpu").config
options = SlurmSystem.resolve_slurm_options(
    config=config,
    nodes=4,
    qos="debug",
    desired_wall_time="02:00:00",
)

if not options.honored:
    print(f"Falling back to the {options.qos} qos: {options.reason}")
```

A requested target is a preference, not an assertion. mache honors it when the
machine's metadata allows it and otherwise resolves the default target,
setting `honored = False` and putting a printable explanation in `reason`. A
request is not honored when:

- the target is not in the machine's `[parallel]` `queues` / `partitions` /
    `qos` list,
- clamping the node count to the target's `min_nodes`/`max_nodes` would fall
    below `min_nodes_allowed`, or
- `desired_wall_time` is longer than the target's `max_wallclock`.

A constraint can be requested the same way. Unlike a queue, partition or QOS,
it has no node-count or wall-clock metadata and no `[constraint.*]` section, so
it is validated only against the machine's `[parallel] constraints` list: a
constraint that is not on that list falls back to the machine's default with a
`reason`, exactly as the other targets do, and a machine that defines no
constraints ignores the request entirely.

Clamping the node count on its own does *not* prevent a target from being
honored. The clamp is reported through `effective_nodes` and `adjustment`, and
`min_nodes_allowed` is the guard for a clamp the caller cannot live with.

`requested` values of `None`, an empty string, and placeholders of the form
`<<<default>>>` all mean "no target was requested", so config-driven callers
can pass their raw config value through without guarding against unset
placeholders.

A request is also ignored, rather than denied, when the machine defines no
targets of that type at all. Machines hang a concept like "debug" off
different axes -- a partition on Chrysalis, a QOS on Frontier and Perlmutter,
a queue on Aurora -- so a caller that asks on more than one axis should not be
told its request was refused on the axes the machine does not use. There was
no choice to deny, so `honored` stays `True` and `reason` stays `None`. A
target missing from a list the machine *does* define is still a denied
request.

## Requesting a target without naming its axis

Asking on every axis is still awkward for a caller whose intent is simply
"use this machine's debug target". `scheduler_target` says it once and lets
mache work out which axis this machine uses:

```python
options = SlurmSystem.resolve_slurm_options(
    config=config,
    nodes=2,
    scheduler_target="debug",
    desired_wall_time="00:20:00",
)
```

This selects the `debug` partition on Chrysalis, the `debug` QOS on Frontier
and Perlmutter (leaving the default `batch` partition in place on Frontier),
and the `debug` queue on Aurora, with no spurious `reason` on any of them.
Slurm machines are searched partitions-first and then QOS; PBS and Flux
machines schedule by queue, so only queues are searched. `partition`, `qos` and `queue`
take precedence on the axis they name, so a caller can set a broad
`scheduler_target` and still pin one axis explicitly.

Once an axis is chosen the target is resolved exactly as if it had been
requested there, so it is still subject to that target's node and wall-clock
metadata: `scheduler_target="debug"` with a three-hour wall time on Frontier
falls back to the `normal` QOS and says why. A name that appears on no axis at
all is a genuine failed request, and the `reason` lists what each axis does
offer.

When `desired_wall_time` is given, the returned `wall_time` is that value
capped at the selected target's `max_wallclock`. The same capping is available
on its own:

```python
from mache.parallel.system import cap_wall_time

cap_wall_time("04:00:00", "00:30:00")  # "00:30:00"
```

Note that mache resolves the partition and the QOS independently and has no
concept of one being valid only with the other. A caller that requests both is
responsible for asking for a combination its machine accepts.

## Wall-clock limits that depend on job size

On some machines, the maximum wall time depends on how many nodes a job asks
for. Frontier's `batch` partition allows 2 hours for 1-91 nodes, 6 hours for
92-183 nodes, and 12 hours above that. These machines describe their policy
with `max_wallclock_bins` rather than a single `max_wallclock` (see
{ref}`dev-new-config-file`), and mache selects the bin that matches the
resolved node count:

```python
options = SlurmSystem.resolve_slurm_options(config=config, nodes=8)
options.max_wallclock  # "02:00:00" on Frontier

options = SlurmSystem.resolve_slurm_options(config=config, nodes=200)
options.max_wallclock  # "12:00:00" on Frontier
```

When both a partition and a QOS set a limit, the more restrictive of the two
is reported, and that is also the limit `wall_time` is capped at.

(users-parallel-placement)=

## Placing concurrent launches within one allocation

`get_parallel_command()` normally asks for resources in the abstract -- this
many tasks, this many CPUs each -- and lets the machine decide where the work
runs. That is enough while a tool runs one piece of work at a time. As soon as
it wants to run two inside the same allocation, the two launches are given
overlapping resources or, more often, the second waits until the first has
finished.

```{note}
`placement`, `memory_cap` and `memory_per_node` are new in v3.12.0. A tool
that depends on them should require at least that version rather than test
for the capability: on an older `mache`, `get_parallel_command()` takes no
`placement` at all, and a launch that expected to be confined to part of a
node would instead be free to use the whole allocation -- which looks like a
working run right up until two of them collide.
```

```{note}
`ResourcePlacement.cores` changed shape in v4.0.0, from one flat set of
cores for the whole launch to one set per node. A launch on a single node is
written `cores=[[0, 1, 2, 3]]` where it used to be `cores=[0, 1, 2, 3]`.
Passing the old shape raises `ValueError` rather than being misread, and the
message says so.

The flat set could not describe a launch spanning nodes anywhere the launcher
binds cores explicitly, since it required every core number to be unique and
those numbers are node-local -- so two nodes could not both use core 0, which
is the ordinary case.
```

An optional `placement` says where a launch should run:

```python
from mache import MachineInfo
from mache.parallel import ResourcePlacement, get_parallel_system

parallel_system = get_parallel_system(MachineInfo().config)

placement = ResourcePlacement(
    nodes=["nid001373"],
    cores=[list(range(8, 16))],
)
command = parallel_system.get_parallel_command(
    args=["./run_step.py"],
    ntasks=1,
    cpus_per_task=8,
    placement=placement,
)
```

A placement carries three things: the nodes the launch may use, the cores it
may use on each of them -- one set per node, in the same order -- and how many
GPUs it needs in total. mache renders them into whatever the machine's
launcher needs, so callers do not have to know which flags a given site takes.

There is one set of cores even for a launch on one node, and one for a launch
that names no node at all, which is what `[list(range(8, 16))]` above is.

A call without a placement produces exactly the command it produced before
this feature existed.

### Finding the nodes to place onto

A placement names nodes, so a caller has to know what they are called.
`node_names` gives the hostnames of the nodes the allocation holds, in the
order the batch system lists them:

```python
names = parallel_system.node_names
if names is None:
    print("this system does not name its nodes")
else:
    print(f"the allocation holds {names}")
```

It is `None` on a system with no allocation to describe, such as a login
node. On Slurm it comes from expanding the hostlist expression the job's own
environment carries; on PBS it comes from the job's node file, with repeats
dropped where a site writes one line per rank slot; on `single_node` it is
the machine's own hostname.

The names are read the first time they are asked for rather than when the
system is built, which matters for a caller that starts a process per unit of
work: only the process laying out placements pays for it.

For the same reason, the node *count* comes from the job's environment where
that carries it, and the batch system is asked only when it does not. A
caller running many short processes inside one allocation would otherwise ask
the scheduler once per process, and sites ask that batch-system queries stay
to a couple a minute in aggregate.

### Finding the cores to place onto

A placement also names cores, by id, and `cores_per_node` does not say which
ids those are. It counts physical cores, and every supported machine exposes
its hardware threads, so a job may use about twice that many ids; some sites
also hold ids back for themselves. `usable_core_ids` gives one id per
physical core the job may use on a node, `cores_per_node` of them, in order:

```python
ids = parallel_system.usable_core_ids
placement = ResourcePlacement(
    nodes=names[:1],
    cores=[ids[:8]],
)
```

Take a placement's cores from here rather than from `range(cores_per_node)`.
That numbering is one thread per core only by accident of the usual Linux
enumeration, and on Aurora, which holds back ids 0 and 52 and their siblings,
it names a core the job was never given, which PALS refuses. There the ids
are 1-51 and 53-103; on Perlmutter they are 0-127, and on Frontier 1-7, 9-15
and so on to 63, with every eighth id held back.

The ids are what the kernel allows this process, reduced to one per physical
core by what the kernel says shares a core, and held to `cores_per_node`.
Nodes in an allocation are taken to be alike, as `cores_per_node` already
assumes. A node offering *fewer* cores than the config counts is reported
with a warning, since a placement sized from the config would ask for a core
that is not there. A node offering more is not: a login node's `login_cores`
and a `single_node` override are deliberate caps, and the first
`cores_per_node` cores are used. A reading that leaves fewer than half the
configured cores is not believed at all -- the process may have been started
bound to a corner of the node -- and `range(cores_per_node)` is used instead,
with a warning.

Like `node_names`, the ids are read the first time they are asked for.

### Checking what a machine supports

Not every machine can confine a launch. Check before running things
concurrently, rather than discovering the answer as a hang or as silent
oversubscription:

```python
from mache.parallel import PlacementSupport

support = parallel_system.placement_support
if support is PlacementSupport.NONE:
    print("this machine cannot place launches; run steps one at a time")
elif support is PlacementSupport.CPU_BINDING:
    print("placement is by CPU binding, which the work itself could ignore")
```

The three values are:

- `PlacementSupport.SCHEDULER` -- the batch system reserves what each launch
    asks for, so a launch cannot exceed what it was given. This is Slurm 20.11
    and newer.
- `PlacementSupport.CPU_BINDING` -- the launcher binds each task to specific
    cores, which keeps concurrent launches apart but reserves nothing. Work
    that rebinds itself is not prevented from doing so. This is Slurm before
    20.11, PBS with PALS, and `single_node`.
- `PlacementSupport.NONE` -- there is no mechanism here. Passing a placement
    raises `ValueError` rather than producing a command that would be accepted
    and then silently do nothing.

This is determined at run time from the launcher actually present, not from
the machine's config, because a site can be upgraded without its mache config
changing.

### GPUs are a total, not a count per task

`ResourcePlacement.gpus` is the number of GPUs for the whole launch. This is
deliberately unlike `cpus_per_task`: asking for a number of GPUs *per task*
was measured not to confine a launch on either of the GPU machines mache
supports, while a per-launch total does.

`gpus` defaults to 0, and 0 is rendered as an explicit request for *no* GPUs.
On Slurm this matters more than it sounds: a launch that says nothing about
GPUs is read as claiming every one on the node, so the next launch waits.
Callers whose work uses no GPUs -- most of them -- get correct behavior
without having to know GPUs were ever a consideration.

On PALS the same request is belt and braces rather than the mechanism that
makes concurrency work, since nothing there reserves a GPU in the first
place. See {ref}`users-parallel-pals-gpus`.

### Which cores are honored

`cores` is a set of explicit core numbers per node rather than a count,
because the usable cores on a node may not be contiguous and may not start at
zero -- Aurora reserves core 0 and cores 49-52 -- and because a count cannot
say *which* cores.

Core numbers are node-local, so two nodes in the same placement may perfectly
well both offer core 0, and normally do:

```python
placement = ResourcePlacement(
    nodes=["nid001373", "nid001374"],
    cores=[[0, 1, 2, 3], [0, 1, 2, 3]],
)
```

Tasks fill each node in turn, as the launchers distribute them, and each task
then takes its cores from the node it landed on. `total_cores` says how many
cores the placement gives the launch in all.

How much of the sets is honored depends on the mechanism:

- where the scheduler reserves resources, only the sizes are used; Slurm is
    asked for that many cores and picks which ones itself, and an explicit
    core list is rejected outright alongside `-c`. A launch spanning nodes
    names the node of every task (`-m arbitrary`), because Slurm otherwise
    puts more tasks on whichever node has more cores free
- where placement is by CPU binding, the sets are used exactly as given, in
    order, split into one contiguous chunk of `cpus_per_task` cores per task

Either way, mache raises `ValueError` if a node's set is too small for the
tasks that land on it, and says which node.

(users-parallel-pals-gpus)=

### Assigning GPUs on PBS with PALS

PALS has no scheduler to hand out GPUs, so mache has to be told *which*
devices a launch gets:

```python
placement = ResourcePlacement(
    nodes=["x4401c1s0b0n0"],
    cores=[list(range(1, 9))],
    gpus=1,
    gpu_ids=[[2]],
)
```

`gpu_ids` holds one set per node, like `cores`, of indices from 0 to
`gpus_per_node - 1`, and the sets add up to `gpus`. A flat list such as
`[2]` is accepted for a placement on one node. mache maps the indices to
whatever form the machine uses, including Aurora's `device.tile` addressing;
`get_gpu_device_names()` returns those names. Only the caller knows about
every launch running at that moment, so only the caller can assign disjoint
GPUs -- mache renders what it is given and never guesses. A placement with
`gpus > 0` and no `gpu_ids` raises on PALS.

Where the machine has an ordered `gpu_bind = list:...` binding list, as
Aurora does, each task gets its own share of its node's GPUs through
`--gpu-bind list:`. As with the CPU list, PALS applies one node's list to
every node, so a launch spanning nodes must use the same indices on each of
them; a node with fewer tasks may use the front of the first node's set.
Elsewhere -- `CUDA_VISIBLE_DEVICES` on Polaris -- the vendor's visible-device
variable, named by `gpu_visible_devices_var`, is set for the whole launch,
and every node must be given the same set.

`gpu_ids` is ignored where the scheduler assigns GPUs itself, which is every
Slurm machine.

A placement with no GPUs sets the variable to an empty value. Note that this
is weaker than the equivalent on Slurm: PALS reserves nothing, so a launch
that stays quiet about GPUs does not block the next one, and how much an
empty value actually hides has not been measured. An empty
`CUDA_VISIBLE_DEVICES` means "no devices", but an empty `ZE_AFFINITY_MASK`
may instead mean "no mask", which is every tile. Do not rely on it to keep a
GPU launch and a CPU launch off the same device -- give the GPU launch
explicit `gpu_ids` instead.


### What a placement overrides

A placement is the authority on which resources a launch gets, so it
supersedes the machine's config options that describe spreading a launch over
a whole node:

- `distribution` and the legacy `placement` config option are dropped, since
    the placement has already said which nodes and how many cores the launch
    gets
- `cpu_bind`, `gpu_bind` and `mem_bind` are dropped when they name specific
    cores or devices, as Aurora's do; a placement with GPUs on PALS renders
    its own `--gpu-bind list:` instead
- `cpu_bind` is also dropped wherever the placement renders its own binding
- `gpu_bind` is dropped when the placement asks for no GPUs, and also when it
    is `none`, which asks for no binding at all

A binding *policy* such as `cpu_bind = cores` or `gpu_bind = closest` is kept
where it does not conflict, since it still applies within whatever the launch
was given.

```{note}
`gpu_bind = none` is dropped because keeping it appears to cost a placement
its GPUs. Of four concurrent placed launches on Perlmutter GPU asking for one
GPU each, one was given a GPU and the other three got none, ran anyway and
exited 0. Frontier, whose `gpu_bind` is `closest`, gave all four disjoint
GPUs from a nearly identical command. Dropping `none` takes nothing away,
since Slurm does not bind tasks to GPUs without the option either.
```

```{note}
Verifying GPU placement from inside a launch needs the scheduler's global GPU
identifiers, such as `SLURM_STEP_GPUS`. `CUDA_VISIBLE_DEVICES` is renumbered
per launch, so four launches on four different GPUs all report device `0`.
```

(users-parallel-memory)=

## How much memory a machine has

A caller deciding how many pieces of work fit inside one allocation needs to
know how much memory it has to divide up. `mache` reports it beside the core
and GPU counts:

```python
from mache import MachineInfo
from mache.parallel import get_parallel_system

parallel_system = get_parallel_system(MachineInfo().config)

print(parallel_system.memory_per_node)  # MB on one node
print(parallel_system.memory)  # MB across the whole allocation
```

`memory` is `memory_per_node` times the node count, exactly as `cores` is
`cores_per_node` times the node count. Both are in **MB**, which is the unit
Slurm's memory options default to.

The figure is the memory a job may actually use -- what the site reports as
available, rounded down -- not the hardware capacity of a node. On a Slurm
machine that is the `MEMORY` column of `sinfo`, which is already net of what
the operating system and the site's own services hold back. The two differ by
several percent, and the whole point of the number is that a caller can pack
up to it.

```{warning}
Most shipped values are still estimates, rounded down from the node memory
each site documents, because the figure that matters can only be read off the
machine itself. A config whose value has not been measured there says so in a
comment above the option. Estimates err low on purpose: packing less work than
a node could hold is wasteful, while packing more is a job killed for
exhausting the node.
```

A machine whose config does not set `memory_per_node` reports `None` for both,
rather than `0`, since no machine has no memory. Every machine `mache` ships a
config for sets it; a site-specific or user config may not. The login-node
system always reports `None`: `memory_per_node` describes a compute node, and
a login node neither has that much nor hands out what it does have.

```{note}
`memory_per_node` describes the machine, and a `ResourcePlacement`
deliberately does not carry memory: a placement says *where* a launch runs,
and how much memory it may use is a separate statement, made with a separate
argument -- see {ref}`users-parallel-memory-cap`. Deciding how much each
piece of work may take remains the caller's, because only the caller knows
what else it is running.
```

(users-parallel-memory-cap)=

## Capping the memory a launch may use

`get_parallel_command()` takes an optional `memory_cap`, in MB, which is the
most memory the launch may use on each node it runs on:

```python
command = parallel_system.get_parallel_command(
    args=['./run.py'],
    ntasks=4,
    cpus_per_task=2,
    placement=placement,
    memory_cap=16000,
)
```

It is absent by default. Without it, nothing about memory is rendered and the
command is exactly what it would have been -- which is also what every
existing caller gets.

The unit and the per-node denomination match `memory_per_node`, since that is
the figure a caller divides up between the launches it runs at once.

```{warning}
`memory_cap` is a **cap, not a reservation**. Nothing measured suggests it
sets memory aside for the launch, so staying under a cap does not protect a
launch from a concurrent one that ignores its own. What it does do, where the
batch system acts on it, is kill the launch for exceeding it: a step allowed
1024 MB and told to allocate 4 GB is killed at 960 MB on Perlmutter GPU and
on Frontier.
```

### Where a cap is worth anything

Not every machine will hold a launch to a cap, so `mache` renders one only
where it will be acted on, and reports which kind of machine this is:

```python
from mache.parallel import MemoryCapSupport

if parallel_system.memory_cap_support is MemoryCapSupport.NONE:
    print('memory caps are not enforced here')
```

- `MemoryCapSupport.ENFORCED` -- the batch system holds the launch to its cap
    and kills it for exceeding it. Slurm 20.11 and newer.
- `MemoryCapSupport.NONE` -- nothing here will hold a launch to a cap, so
    `mache` renders none. Either the launcher has no memory option at all, as
    PALS on Aurora does not, or it accepts one and does not act on it, as
    Chrysalis's Slurm does with `--mem`.

Passing a cap to a machine that reports `NONE` is not an error and does not
raise: the work still runs correctly, it is simply unprotected. This differs
from passing a placement to a machine that cannot honor one, which does
raise, because that means concurrent launches collide rather than merely go
unguarded. Check `memory_cap_support` when it matters that the cap is real.

```{note}
`mache` renders nothing on a machine that will not act on a cap, rather than
rendering an option the machine accepts and ignores. A figure on the command
line that nothing keeps reads to anyone who sees the command as a safety net
that is not there.
```

### What a placement does not do about memory

A placement does not cap memory on its own. A placed single-core launch and
an unplaced control, neither mentioning memory, both allocated twice what a
single core's proportional share of the node would be, and neither was
touched -- measured on Perlmutter CPU and Frontier. Asking Slurm for exactly
the cores a launch needs does not hand it a slice of the node's memory to go
with them.

The reassuring half of the same result is that saying nothing about memory
does not repeat the trap that saying nothing about GPUs sets. An unstated
memory requirement is not read as a claim on the node's memory: four
concurrent launches that say nothing about it start together and run.
