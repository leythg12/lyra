import { ButtonLink, EmptyState } from "@/components/ui";

export function NotFoundPage() {
  return (
    <EmptyState icon="search" title="Page not found" action={<ButtonLink to="/" variant="primary">Go to dashboard</ButtonLink>}>
      The page you're looking for doesn't exist or was moved.
    </EmptyState>
  );
}
