import { useState } from "react";
import { ChevronDown, ChevronRight, FlaskConical } from "lucide-react";

const SEEDED_ACCOUNTS = [
  {
    name: "Alex Rivera",
    phone: "9876543210",
    orders: [
      {
        id: "ORD-1001",
        item: "Wireless Headphones",
        status: "out_for_delivery",
        amount: "INR 149.99",
        rule: "Tracking / cancel blocked (out for delivery)",
      },
      {
        id: "ORD-1002",
        item: "Mechanical Keyboard",
        status: "delivered (3d ago)",
        amount: "INR 129.00",
        rule: "14-day return eligible (speak reason: damaged -> specialist review)",
      },
    ],
  },
  {
    name: "Priya Nair",
    phone: "9876543211",
    orders: [
      {
        id: "ORD-1003",
        item: "Smartwatch",
        status: "delivered (25d ago)",
        amount: "INR 249.50",
        rule: "Return window expired (> 14 days)",
      },
      {
        id: "ORD-1004",
        item: "Clearance Earbuds",
        status: "delivered (2d ago)",
        amount: "INR 39.99",
        rule: "Final-sale item (return excluded)",
      },
    ],
  },
  {
    name: "Sam Carter",
    phone: "9876543212",
    orders: [
      {
        id: "ORD-1005",
        item: "4K Monitor",
        status: "processing",
        amount: "INR 399.00",
        rule: "Cancel eligible + automatic prepaid refund",
      },
      {
        id: "ORD-1006",
        item: "USB-C Hub",
        status: "shipped",
        amount: "INR 49.99",
        rule: "Already shipped (cancel ineligible)",
      },
      {
        id: "ORD-1007",
        item: "Laptop Stand",
        status: "cancelled",
        amount: "INR 59.00",
        rule: "Already cancelled",
      },
    ],
  },
];

export function TestCheatSheet() {
  const [open, setOpen] = useState(false);

  return (
    <div className="rounded-xl border border-slate-200 bg-white">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center justify-between px-3.5 py-2.5 text-left text-xs font-semibold text-slate-700 hover:bg-slate-50"
      >
        <span className="flex items-center gap-2">
          <FlaskConical className="h-3.5 w-3.5 text-indigo-600" />
          Seeded Test Accounts &amp; Rules (seed.py)
        </span>
        {open ? <ChevronDown className="h-4 w-4 text-slate-400" /> : <ChevronRight className="h-4 w-4 text-slate-400" />}
      </button>

      {open && (
        <div className="border-t border-slate-100 px-3.5 py-3 text-xs text-slate-600">
          <div className="space-y-3">
            {SEEDED_ACCOUNTS.map((acct) => (
              <div key={acct.phone} className="rounded-lg bg-slate-50 p-2.5">
                <div className="flex items-center justify-between font-semibold text-slate-800">
                  <span>{acct.name}</span>
                  <span className="font-mono text-indigo-700">{acct.phone}</span>
                </div>
                <ul className="mt-1.5 space-y-1">
                  {acct.orders.map((ord) => (
                    <li key={ord.id} className="flex flex-col gap-0.5 border-l-2 border-slate-200 pl-2">
                      <span className="font-mono text-[11px] font-medium text-slate-800">
                        {ord.id} · {ord.item} ({ord.status}, {ord.amount})
                      </span>
                      <span className="text-[11px] text-slate-500">{ord.rule}</span>
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
          <p className="mt-2.5 text-[11px] text-slate-500">
            Note: All seeded orders above are INR 39.99–399.00. Saying an item arrived{" "}
            <span className="font-medium text-slate-700">damaged</span>, asking for a specialist, or
            failing OTP twice triggers a warm handoff card; orders &ge; INR 5,000 also trigger
            specialist review.
          </p>
        </div>
      )}
    </div>
  );
}
