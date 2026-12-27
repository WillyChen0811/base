"""封盘任务管理器

提供任务状态持久化、中断恢复、临时文件清理等功能。
"""

import os
import json
import shutil
import tempfile
import threading
from datetime import datetime
from typing import Optional, Dict, Callable
from dataclasses import dataclass, asdict
from enum import Enum


class TaskStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class SealTask:
    """封盘任务"""
    task_id: str
    project_code: str
    project_path: str
    source_video_dir: Optional[str]
    status: str
    stage: str
    progress_current: int
    progress_total: int
    temp_dir: Optional[str]
    created_at: str
    updated_at: str
    error_message: Optional[str] = None
    result: Optional[dict] = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> 'SealTask':
        return cls(**data)


class SealTaskManager:
    """封盘任务管理器（单例）"""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, state_dir: str = None):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, state_dir: str = None):
        if self._initialized:
            return
        self._initialized = True

        # 状态文件目录
        if state_dir:
            self._state_dir = state_dir
        else:
            self._state_dir = os.path.join(tempfile.gettempdir(), 'seal_tasks')
        os.makedirs(self._state_dir, exist_ok=True)

        # 运行中的任务
        self._running_tasks: Dict[str, SealTask] = {}
        self._task_lock = threading.Lock()

        # 启动时清理残留任务
        self._cleanup_stale_tasks()

    @property
    def _state_file(self) -> str:
        return os.path.join(self._state_dir, 'tasks.json')

    def _cleanup_stale_tasks(self):
        """清理残留的任务和临时文件"""
        try:
            if not os.path.exists(self._state_file):
                return

            with open(self._state_file, 'r', encoding='utf-8') as f:
                tasks_data = json.load(f)

            cleaned = []
            for task_data in tasks_data:
                task = SealTask.from_dict(task_data)

                # 清理运行中但实际已中断的任务
                if task.status == TaskStatus.RUNNING.value:
                    # 清理临时目录
                    if task.temp_dir and os.path.exists(task.temp_dir):
                        shutil.rmtree(task.temp_dir, ignore_errors=True)
                    # 标记为失败
                    task.status = TaskStatus.FAILED.value
                    task.error_message = "任务被中断（应用重启）"
                    task.updated_at = datetime.now().isoformat()

                # 只保留最近的已完成/失败任务（用于查看历史）
                if task.status in [TaskStatus.COMPLETED.value, TaskStatus.FAILED.value]:
                    cleaned.append(task.to_dict())

            # 保存清理后的状态
            with open(self._state_file, 'w', encoding='utf-8') as f:
                json.dump(cleaned[-100:], f, ensure_ascii=False, indent=2)  # 只保留最近100条

        except Exception as e:
            print(f"清理残留任务失败: {e}")

    def _save_state(self):
        """保存任务状态到文件"""
        try:
            # 合并运行中的任务和历史任务
            all_tasks = []

            # 加载历史任务
            if os.path.exists(self._state_file):
                with open(self._state_file, 'r', encoding='utf-8') as f:
                    all_tasks = json.load(f)

            # 更新运行中的任务
            with self._task_lock:
                for task in self._running_tasks.values():
                    # 移除旧的同 ID 任务
                    all_tasks = [t for t in all_tasks if t['task_id'] != task.task_id]
                    all_tasks.append(task.to_dict())

            # 保存
            with open(self._state_file, 'w', encoding='utf-8') as f:
                json.dump(all_tasks[-100:], f, ensure_ascii=False, indent=2)

        except Exception as e:
            print(f"保存任务状态失败: {e}")

    def is_project_running(self, project_code: str) -> bool:
        """检查项目是否正在封盘"""
        with self._task_lock:
            for task in self._running_tasks.values():
                if task.project_code == project_code and task.status == TaskStatus.RUNNING.value:
                    return True
        return False

    def create_task(
        self,
        project_code: str,
        project_path: str,
        source_video_dir: Optional[str] = None
    ) -> Optional[SealTask]:
        """创建封盘任务"""
        # 检查是否已有运行中的任务
        if self.is_project_running(project_code):
            return None

        task_id = f"{project_code}_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        now = datetime.now().isoformat()

        task = SealTask(
            task_id=task_id,
            project_code=project_code,
            project_path=project_path,
            source_video_dir=source_video_dir,
            status=TaskStatus.PENDING.value,
            stage="pending",
            progress_current=0,
            progress_total=0,
            temp_dir=None,
            created_at=now,
            updated_at=now
        )

        with self._task_lock:
            self._running_tasks[task_id] = task

        self._save_state()
        return task

    def start_task(self, task_id: str, temp_dir: str):
        """标记任务开始运行"""
        with self._task_lock:
            if task_id in self._running_tasks:
                task = self._running_tasks[task_id]
                task.status = TaskStatus.RUNNING.value
                task.temp_dir = temp_dir
                task.updated_at = datetime.now().isoformat()
        self._save_state()

    def update_progress(self, task_id: str, stage: str, current: int, total: int):
        """更新任务进度"""
        with self._task_lock:
            if task_id in self._running_tasks:
                task = self._running_tasks[task_id]
                task.stage = stage
                task.progress_current = current
                task.progress_total = total
                task.updated_at = datetime.now().isoformat()
        # 进度更新频繁，不每次都保存文件

    def complete_task(self, task_id: str, result: dict):
        """标记任务完成"""
        with self._task_lock:
            if task_id in self._running_tasks:
                task = self._running_tasks[task_id]
                task.status = TaskStatus.COMPLETED.value if result.get('success') else TaskStatus.FAILED.value
                task.result = result
                task.error_message = result.get('message') if not result.get('success') else None
                task.updated_at = datetime.now().isoformat()
                # 清理临时目录已在 seal_project 的 finally 中处理
                task.temp_dir = None
        self._save_state()

        # 从运行中移除
        with self._task_lock:
            if task_id in self._running_tasks:
                del self._running_tasks[task_id]

    def fail_task(self, task_id: str, error_message: str):
        """标记任务失败"""
        with self._task_lock:
            if task_id in self._running_tasks:
                task = self._running_tasks[task_id]
                task.status = TaskStatus.FAILED.value
                task.error_message = error_message
                task.updated_at = datetime.now().isoformat()
                # 清理临时目录
                if task.temp_dir and os.path.exists(task.temp_dir):
                    shutil.rmtree(task.temp_dir, ignore_errors=True)
                task.temp_dir = None
        self._save_state()

        # 从运行中移除
        with self._task_lock:
            if task_id in self._running_tasks:
                del self._running_tasks[task_id]

    def get_running_tasks(self) -> list:
        """获取运行中的任务列表"""
        with self._task_lock:
            return [task.to_dict() for task in self._running_tasks.values()]

    def get_task(self, task_id: str) -> Optional[SealTask]:
        """获取任务"""
        with self._task_lock:
            return self._running_tasks.get(task_id)


# 全局实例
_task_manager: Optional[SealTaskManager] = None


def get_task_manager(state_dir: str = None) -> SealTaskManager:
    """获取任务管理器实例"""
    global _task_manager
    if _task_manager is None:
        _task_manager = SealTaskManager(state_dir)
    return _task_manager
