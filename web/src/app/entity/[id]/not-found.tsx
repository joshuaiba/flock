import Link from "next/link";
import { Empty } from "@/components/Empty";
import { Footer } from "@/components/Footer";
import "./entity.css";

export default function NoOrganization() {
  return (
    <>
      <main className="entity-main relative mx-auto max-w-[71.75rem] px-4 sm:px-6">
        <Empty title="No organization by that number">
          It may have been merged into another record.{" "}
          <Link prefetch={false} href="/graph">
            Back to the graph
          </Link>
        </Empty>
      </main>
      <Footer />
    </>
  );
}
