class Person:
  def __init__(self, name):
    self.name = name

  def welcome(self):
    message = self.greet()
    print(message + "! Welcome to our website.")
  def greet(self):
    return "Hello, " + self.name


p1 = Person("Tobias")
p1.welcome()