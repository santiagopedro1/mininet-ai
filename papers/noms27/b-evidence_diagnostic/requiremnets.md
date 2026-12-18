Here are my initial requirements:

1. **Base Input/State:** The agents need to analyze all network switches, input traffic, output traffic per interface, and interface capacity. They also need the forwarding rules in an easy-to-understand format (e.g., `s1eth1->s1eth2: [traffic amount]`).
2. **Network Errors to Inject:**
   - Invalid forwarding rule (missing rule/blackhole).
   - Output interface capacity is smaller than the traffic attempting to egress (congestion/bottleneck).
   - Interface down.
3. **Experiment Cases (Evidence & Diagnostic):**
   - **Case 1:** Agent with system 2 model verifies if there is a problem and finds what type of failure it is in the exact same LLM call.
   - **Case 2:** Agent with system 1 model verifies if there is a problem in the logs, and then triggers a *second* call to S1 to find the type of failure it is.
   - **Case 3:** Agent with system 1 model verifies if there is a problem in the logs, and then sends the context to Agent with system 2 model to find the type of failure it is.
   - **Case 4:** Same as Case 2, but if confidence score is below a threshold, Agent with system 1 model will send the context to Agent with system 2 model to find the type of failure it is.
4. **Metrics to Measure:**
   - Latency of the solution (end-to-end time).
   - Accuracy of the diagnostics.
   - Specifically for Case 4: Count of how many times Agent with system 2 model was called.

Create 5 logs with no errors, 5 logs with invalid forwarding rules, 5 logs with output interface capacity issues, and 5 logs with interface down errors.