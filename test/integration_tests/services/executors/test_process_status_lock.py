# Copyright 2019-2026 SURF, GÉANT, ESnet.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The status writes that claim a process for an executor must read the row under their lock, not from the session."""

from uuid import uuid4

import pytest
from sqlalchemy import update

from orchestrator.core.db import ProcessTable, db
from orchestrator.core.services.executors.celery import _celery_set_process_status_resumed
from orchestrator.core.services.executors.threadpool import _set_process_status_running
from orchestrator.core.workflow import ProcessStatus


@pytest.fixture
def failed_process(test_workflow):
    process = ProcessTable(process_id=uuid4(), workflow_id=test_workflow.workflow_id, last_status=ProcessStatus.FAILED)
    db.session.add(process)
    db.session.commit()
    return process.process_id


@pytest.mark.parametrize(
    "set_status,message",
    [
        pytest.param(_celery_set_process_status_resumed, "Process has incorrect status to resume", id="celery_resumed"),
        pytest.param(
            _set_process_status_running,
            "Process is awaiting its parallel branches and cannot be started or resumed",
            id="threadpool_running",
        ),
    ],
)
def test_set_status_refuses_awaiting_branches_read_from_the_locked_row(failed_process, set_status, message):
    """The session keeps holding the process as FAILED while its row already says AWAITING_BRANCHES.

    The row changes on the session's connection, where the ORM does not hear of it, as it does not hear of another
    transaction's commit between its load and its row lock.
    """
    process = db.session.get(ProcessTable, failed_process)
    assert process.last_status == ProcessStatus.FAILED
    db.session.connection().execute(
        update(ProcessTable)
        .where(ProcessTable.process_id == failed_process)
        .values(last_status=ProcessStatus.AWAITING_BRANCHES)
    )

    with pytest.raises(Exception, match=message):
        set_status(failed_process)

    assert process.last_status == ProcessStatus.AWAITING_BRANCHES
    db.session.expire_all()
    assert db.session.get(ProcessTable, failed_process).last_status == ProcessStatus.AWAITING_BRANCHES
