# Copyright 2019-2026 ESnet, GÉANT, SURF.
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

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from unittest import mock
from uuid import UUID

import pytest
from deepdiff import DeepDiff
from sqlalchemy import event, select

from orchestrator.core.db import ProcessStepTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.services.processes import fork_save_var
from orchestrator.core.testing.fixtures import _wrapped_database
from orchestrator.core.workflow import Step, conditional, make_step_function


def assert_no_diff(expected, actual, exclude_paths=None):
    diff = DeepDiff(expected, actual, ignore_order=True, exclude_paths=exclude_paths)
    prettydiff = f"Difference: {json.dumps(diff, indent=2, default=lambda x: str(x))}"

    assert diff == {}, f"Difference between expected and actual output\n{prettydiff}"


def safe_delete_product_block_id(product_block_class):
    """Safely delete product_block_id from product block class if its defined.

    When a product block is not defined within a fixture function, the product_block_id
    is stored inside the class and is kept through multiple tests,
    which results in a foreign key error product block does not exist.
    """
    try:
        del product_block_class.product_block_id
    except AttributeError:
        pass


# By default Pydantic v2 includes documentation urls in the errors.
# Update these urls when upgrading Pydantic.
URL_MISSING = {"url": mock.ANY}
URL_STR_TYPE = {"url": mock.ANY}
URL_PARSING = {"url": mock.ANY}
URL_VALUE = {"url": mock.ANY}


@contextmanager  # noqa: F821
def extend_list_context(target_list: list, items: list):
    """Extend the target_list with the given items for the duration of the context.

    After leaving the context the target_list is restored to whatever content it had before.
    """
    try:
        target_list_copy = deepcopy(target_list)
        target_list.extend(items)
        yield target_list
    finally:
        target_list[:] = target_list_copy


def contains_key(value, key: str) -> bool:
    """Whether ``key`` is a key in ``value`` or in a dict nested in it, at any depth."""
    if not isinstance(value, dict):
        return False
    return key in value or any(contains_key(nested, key) for nested in value.values())


def wrap_the_exit_of(group: Step, wrap: Callable[[Step], Step]) -> Step:
    """Replace the last sub-step of ``group``, its Exit, by ``wrap`` of it, as an author can, and return ``group``."""
    assert group.sub_steps is not None
    group.sub_steps[-1] = wrap(group.sub_steps[-1])
    return group


def _delegating_wrapper(exit_step: Step) -> Step:
    """Return a step of a hand-written wrapper that has the name of ``exit_step`` and delegates to it."""
    return make_step_function(lambda state: exit_step(state), exit_step.name)


#: The ways an author can have wrapped the Exit sub-step of a step group, for :func:`wrap_the_exit_of`.
EXIT_WRAPPERS = [
    pytest.param(lambda exit_step: exit_step, id="exit-as-generated"),
    pytest.param(lambda exit_step: conditional(lambda _: True)(exit_step)[0], id="exit-wrapped-by-conditional"),
    pytest.param(_delegating_wrapper, id="exit-wrapped-by-hand"),
]


@pytest.fixture(autouse=True)
def no_fork_save() -> Iterator[None]:
    """Leave the decision on saving a parallel step unset before and after each test."""
    token = fork_save_var.set(None)
    yield
    fork_save_var.reset(token)


def get_main_log(process_id: UUID) -> list[ProcessStepTable]:
    """Return the rows of the main log of a process, oldest first: the rows that no relation points to."""
    return list(
        db.session.scalars(
            select(ProcessStepTable)
            .where(
                ProcessStepTable.process_id == process_id,
                ProcessStepTable.step_id.not_in(select(ProcessStepRelationTable.child_step_id)),
            )
            .order_by(ProcessStepTable.completed_at)
        )
    )


@contextmanager
def record_statements() -> Iterator[list[str]]:
    """Record the SQL statements that the engine executes during the block, and yield the list they are added to."""
    statements: list[str] = []

    def record_statement(_connection, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = _wrapped_database().engine
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
