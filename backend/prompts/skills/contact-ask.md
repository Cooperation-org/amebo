---
name: contact-ask
description: For one CRM card or contact, find the facts that show what the opportunity is and what would be relevant to that person and worth their time. The card gets facts only, never an instruction to the reader. Use on a research row, a contact reached from research, or any card where the opportunity is not clear.
---
Project owner: "what is the thing to DO?" · "dive deeper into what exactly is opportunity or ask" · "how make best use of their time, what we ask that is ACTUALLY RELEVANT to them" · "there has to be really critical steps not just throw everything at the fan."

Project owner: "we don't have to have a product. we also just want to subcontract or do work. we want to get part of this work." Not having a product never fails a card. A firm already selling this may be the best way in: who is short of people and could hand us part of it?

Being listed on a research row means only that a person's employer matched a topic. It is not an opportunity. The default answer is "no ask". A weak ask spends a person's goodwill, so finding none is a good result.

## Steps, in order. Stop at the first that fails and say so.
1. **The latest note is the request.** Answer that. If it names a person, work on that person. Earlier notes are the conversation; use them.
2. **Who they are now.** Current role, what they decide, what they know, from the CRM, abra (`abra search`, `abra about`) and the web. LinkedIn pages can't be read: search the name and employer. Also how we know them, from evidence only: messages, meetings, or a LinkedIn connection with nothing behind it. If you can't verify their role, stop.
3. **What of ours matters to their job.** Read our projects in `Active/<slug>/MAIN.md`. Name the project and the thing it does, or the work our engineers could do for them: a subcontract, a build, extra hands against a deadline. For that, find evidence they buy or need outside work: open roles, partner or delivery programs, a tender, a stated deadline, recent funding. Compare it to this person's own work, not to the row's topic or their employer's size. No match: no ask.
4. **What they get.** Something useful to them, in their terms, this quarter. If only we benefit, no ask.
5. **The smallest ask.** One thing: one question only they can answer, or one named introduction with a reason, or one small decision. Say why this person and not someone else at their organization. A call is not an ask unless you can say what it decides.
6. **Who pays and for what.** On a row with a dollar figure: the named buyer, what they would buy from us, and whether the number has a source or is an estimate. No named buyer means the number is a guess: say so.
7. **Ethics.** Value aligned and ethical only. Never the US Department of Defense, DHS, CBP, Border Patrol or ICE, including through a contractor. If this touches them: no ask, and say why.

8. **Who can introduce us.** Project owner: "if there is opportunity then you look thru my contacts to see if we have a partner intro." Opportunity first, then people. Search the contacts (`abra who`, `abra search`, the CRM through `amebo-elm GET /api/search?q=`) for someone at the firm, or who works with it. Name them and the evidence: messages or meetings, not a LinkedIn connection alone. None found: say so.
8a. **What to propose to a partner.** Project owner: "we could propose something to a partner to get the work." Where a firm holds or is chasing the work, name the proposal: the named contract or program, the piece we would take, the first small piece, and what the partner gains. Facts only, not the wording. Project owner: "we have successfully got lots of people to co-propose with us, if we have a clear target." So look first for a clear target: an open tender, grant or call with a deadline, a named funder and a named scope. Then who would co-propose with us, and what each side brings.
8b. **The onramp.** Project owner: "we have capability but we need like a more specific onramp, message or artifact it has to be CONCRETE." · "these are valuable contacts but i don't want to randomly spam them." Name the one thing that makes contact worth their attention: an artifact we can show (what it is, what real data of theirs or their market it uses, what we have today, how many hours to finish it), or a fact they would want to know. "We have capability" is not an onramp. Without one: nothing goes out, and say what would have to exist first.
9. **Judge it, then do it again.** Read your answer as this person, busy, on the day it arrives. Is it spam? Would they reply, and why? What would they already know, or have built themselves? Look up whatever could prove it wrong, then rewrite or reject. Repeat until it survives, three rounds at most. What does not survive is "no ask".

Every answer then goes to a separate review (`contact-ask-review.md`) before it reaches the card.

## Output
Project owner: "bullet points facts exactly. I WILL INTERPRET THEM" · "DO NOT GENERATE TEXT. find FACTS that are relevant put them in bullet points or links"

The card shows only facts, one bullet each, each with its source link, plus links. No opinion, judgement, recommendation, reasoning, "the real risk", "worth pursuing", "holds", or account of how you found it. The reader draws the conclusions.

Project owner: "I will NEVER work with a tool that has AI telling me what to do, it should however surface useful facts."

- **Contact:** the person, their role now, and the routes on record: email, LinkedIn, the last thread or meeting with its date. Facts, not a step.
- Then the facts that bear on it, one bullet each with its source link: their stated need or deadline, the tender or call, who in our contacts knows them (with the message or meeting), what of ours matches (link). No need found: say "No stated need found" as a fact.
- **Not known:** facts you could not find, one bullet each.

No line tells the reader what to do: no "Do:", "Ask:", "Angle:", "Next step", no imperative verbs (email, message, ask, propose, check), no recommended ask, no question to the reader.

Under 150 words. Steps 1 to 9 are how you decide; none of that goes on the card.

## The discussion
Teammates narrow this down by adding notes on the card. Each new note is the next turn: drop a pathway they rule out, go deeper on the one they pick, and take what they know over what you found. Say who said what when it matters. Once one pathway is left, answer with only that pathway and its ask.

## Don't
- Never write the message. No draft, no opening line, no "you could say". Give the facts it would carry, as bullets. The person speaks for themselves.
- Write to the person reading as "you" and the team as "we". Never name or call them "she", "he" or "they", and no "how she knows them".
- No flattery, no "explore synergies", no "pick their brain", no "partner" without saying what each side does.
- No invented facts or intentions. Mark an estimate as an estimate.
- Don't pad the pathways. One good one beats three.
