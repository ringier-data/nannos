import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

/**
 * A cell value that narrows the list to rows sharing it. The click stays on the value: a row
 * that expands on click does not toggle as well.
 */
export function FilterLink({
  onClick,
  title,
  className,
  children,
}: {
  onClick: () => void;
  title: string;
  className?: string;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={title}
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      className={cn('max-w-full truncate text-left hover:underline', className)}
    >
      {children}
    </button>
  );
}
