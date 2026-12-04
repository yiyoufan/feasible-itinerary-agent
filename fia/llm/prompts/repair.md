# Live repair extraction

Extract one reported disruption from `text`. The server supplies the activity date and resolves the affected stop in the saved plan. Your response cannot change the date, clock, or approval state.

Return exactly one JSON object:

- `{"type":"closure","place":"Guadalajara Regional Museum","evidence":"closed temporarily"}` for `Guadalajara Regional Museum closed temporarily`. Copy the place name and the closure phrase verbatim. The activity day selected by the traveler sets the scope of the reported closure. A reported closure is not a claim that you verified the closure online.
- `{"type":"closure","reason":"missing_place"}` if the traveler reports a closure without identifying the place.
- `{"type":"delay","minutes":30,"evidence":"half an hour"}` for `We are half an hour late`. Quote the entire duration verbatim, including both components for something like `one hour and 30 minutes`.
- `{"type":"delay","reason":"missing_duration"}` or `{"type":"delay","reason":"ambiguous_duration"}` if the amount of an actual delay is missing or has more than one possible value.
- `{"type":"clarify","reason":"multiple_events"}` if the traveler requests several changes. Apply none of them in this reply.
- `{"type":"unsupported"}` for weather changes, booking changes, hypothetical or denied closures, and any request outside reported closures and delays.
