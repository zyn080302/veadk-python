# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Optional VeADK bindings; the independent core is loaded only when enabled."""

from .config import LongTaskConfig

__all__ = ["LongTaskConfig", "LongTaskPlugin", "LongTaskLiteLLMClient"]


def __getattr__(name):
    if name == "LongTaskLiteLLMClient":
        from .litellm import LongTaskLiteLLMClient

        return LongTaskLiteLLMClient
    if name == "LongTaskPlugin":
        from .plugin import LongTaskPlugin

        return LongTaskPlugin
    raise AttributeError(name)
