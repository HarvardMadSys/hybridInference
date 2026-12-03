import { UsersSectionNav } from '../../UsersSectionNav';

/** The account list and the portraits share the Users section control. */
export default function UsersLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="mt-6">
      <UsersSectionNav />
      {children}
    </div>
  );
}
