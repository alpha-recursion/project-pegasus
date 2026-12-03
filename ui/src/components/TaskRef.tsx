/** Every task reference is a link to its detail page. Consistent everywhere. */

import { Link } from "react-router-dom";

export function TaskRef({ taskRef }: { taskRef: string }) {
  return (
    <Link to={`/tasks/${taskRef}`} className="mono task-ref">
      {taskRef}
    </Link>
  );
}
