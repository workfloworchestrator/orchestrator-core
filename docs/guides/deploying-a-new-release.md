---
# tutorial | how-to | reference | explanation | mixed
diataxis: how-to
reviewed: false
---

# Deploying a New Release
<!-- diataxis: how-to -->

Do the steps in this guide each time that you deploy a new release of your orchestrator. This includes an upgrade of
`orchestrator-core` and a new version of your own application.

Read the upgrade guide of the new version before you start. You find the guides in the menu under Guides, Upgrade Guides.
They list the changes that need more actions from you.

## Procedure
<!-- diataxis: how-to -->

1. Make a backup of the database.
2. Pause the workflow engine. Wait until the engine state is `PAUSED`. In that state, all workflows have stopped. See
   [Pausing the Orchestrator](pause-and-resume.md#pause-and-resume-the-orchestrator).
3. Deploy the new release. Run the database migrations before the new API and workers start:

    ```shell
    python main.py db upgrade heads
    ```

    The [Helm chart](../getting-started/kubernetes.md) runs the migrations in an init container of each API pod.
4. Wait until all old workers have stopped and all new workers are active.
5. Resume the workflow engine.

## Roll Back
<!-- diataxis: how-to -->

If the new release does not operate correctly, deploy the previous release again. If that release cannot use the new
database schema, downgrade the database first.

Before you deploy the new release, record the revisions of the release that is live:

```shell
python main.py db heads
```

To roll back, pause the workflow engine. Then downgrade each branch that the release changed to the recorded revision:

```shell
python main.py db downgrade schema@<revision>
```

Do not use `db downgrade -1`. That command goes back only one migration. Its result is not clear when the `schema`
and `data` branches both have a head. See the [CLI reference](../reference-docs/cli.md#db) for the other options of
the command.

!!! caution
    A downgrade is safe only directly after the deployment. While the new release operates, it writes data that the
    removed tables and columns hold. A downgrade discards that data. Thus the risk of data loss increases with the time
    that the release has been live. The risk also depends on the type of the migrations in the release. If the release
    has been live for some time, do not downgrade the database. Restore the database backup instead.

A downgrade is quicker than a restore of the database backup.
