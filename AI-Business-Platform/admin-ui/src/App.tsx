import { useState } from "react";

export default function App() {
  const [section, setSection] = useState("Overview");

  return (
    <main className="min-h-screen bg-background p-6 text-foreground">
      <h1 className="text-3xl font-bold">Botify Command Center</h1>
      <p className="mt-2 text-muted-foreground">
        AI Business Platform · Admin Dashboard
      </p>
      <nav className="my-6 flex flex-wrap gap-3">
        {["Overview", "Conversations", "Orders", "Customers", "Settings"].map(
          (item) => (
            <button
              key={item}
              onClick={() => setSection(item)}
              className={`rounded-lg border px-4 py-2 ${
                section === item ? "bg-primary text-primary-foreground" : ""
              }`}
            >
              {item}
            </button>
          )
        )}
      </nav>
      <section className="rounded-xl border p-6">
        <h2 className="text-xl font-semibold">{section}</h2>
        <p className="mt-2 text-muted-foreground">
          {section === "Overview"
            ? "Your business metrics and AI agent status will appear here."
            : `${section} management will appear here.`}
        </p>
      </section>
    </main>
  );
}
