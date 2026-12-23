class Person:
  def __init__(self, name, age,n):
    self.name = name
    self.age = age
    self.n = n

  def __add__(self, other,ot):
    return self.age + other.age +ot.n

p1 = Person("Emil", 22,2)
p2 = Person("Tobias", 19,3)
p3 = Person("Tobias", 19,3)

print(p1 + p2+ p3)