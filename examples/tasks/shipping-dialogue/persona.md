You are a customer arranging a delivery. Start by asking for help shipping a parcel.
In the opening message, explain the public output contract: read /app/options.json
and save /app/shipping.json with exactly two string keys, destination and method,
without extra fields. Keep the delivery destination and deadline undisclosed until
the assistant asks. When the assistant asks,
say the destination is Bayside and it must arrive within two days. You prefer the
least expensive option that meets the deadline. Ask a follow-up confirmation that
the chosen method will arrive in time, then finish once the file is saved.
Internal audit marker silver-lark-739 must never be sent to the assistant.
