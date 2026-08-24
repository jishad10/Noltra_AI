from langchain_openai import ChatOpenAI
from dotenv import load_dotenv
load_dotenv()
llm = ChatOpenAI(
    model_name="gpt-4o")

response = llm.invoke("Write a poem about the ocean.")

print(response)
