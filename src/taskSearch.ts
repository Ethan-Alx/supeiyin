import { createContext } from "react";
import type { TaskStatusFilter } from "./jobs";

export type TaskFilter = { query: string; status: TaskStatusFilter };
export const initialFilter: TaskFilter = { query: "", status: "all" };
export const TaskSearch = createContext<(filter: TaskFilter) => void>(() => {});
