import { Link } from "react-router-dom";
import { Compass } from "lucide-react";
import { EmptyState } from "../components/ui/Feedback";
import { Page } from "../components/ui/Page";

export function NotFound() {
  return (
    <Page narrow>
      <EmptyState
        icon={Compass}
        title="This page doesn't exist"
        action={
          <Link className="btn btn-secondary btn-md" to="/">
            <span className="btn-label">Go to home</span>
          </Link>
        }
      >
        The link may be from an older version of Pegasus, or the item was deleted.
      </EmptyState>
    </Page>
  );
}
