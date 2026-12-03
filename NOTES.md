# Meridian Desk - Break It Notes

## Challenge 1: One Call
- Statelessness ("My name is Ravi" -> "What is my name?"): Model did not remember my name across separate calls.
- Blank terminal wait: Had to wait several seconds with no output until the full response finished.
- Return window question: Model either guessed or had no knowledge of Meridian's actual policy.

## Challenge 2: Conversation
- Streaming and multi-turn memory work; running token count increases each turn.
- Unstructured output: asking for order lines from emails produces inconsistent prose formats.
- Sliding window: older turns get dropped once the token limit is reached.
