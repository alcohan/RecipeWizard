-- Recursively expand recipes to component ingredients
DROP VIEW IF EXISTS recipe_ingredients_expanded;
CREATE VIEW recipe_ingredients_expanded AS
WITH RECURSIVE tree AS (
    SELECT ParentRecipe as Id, ParentRecipe, ChildRecipe, ChildIngredient, Quantity, 1 AS level
    FROM connections

    UNION ALL

    SELECT t.Id, c.ParentRecipe, c.ChildRecipe, c.ChildIngredient, c.Quantity * t.Quantity / r.OutputQty, t.level + 1
    FROM connections c
    INNER JOIN tree t ON c.ParentRecipe = t.ChildRecipe
    INNER JOIN recipes r ON t.ChildRecipe = r.Id
    WHERE t.ChildRecipe IS NOT NULL
)
SELECT Id AS recipe_id, ChildIngredient AS ingredient_id, Quantity, level
FROM tree
WHERE ChildIngredient IS NOT NULL;

DROP VIEW IF EXISTS RecipeTotalValues;
CREATE VIEW RecipeTotalValues 
AS SELECT 
  r.Id
  , COALESCE( SUM(i.Weight * rx.Quantity)/r.OutputQty , 0) AS Weight
  , COALESCE( SUM(i.Cost * rx.Quantity)/r.OutputQty , 0) AS Cost
  , COALESCE( SUM(i.Calories * rx.Quantity)/r.OutputQty , 0) AS Calories
  , COALESCE( SUM(i.TTLFatGrams * rx.Quantity)/r.OutputQty , 0) AS TTLFatGrams
  , COALESCE( SUM(i.SatFatGrams * rx.Quantity)/r.OutputQty , 0) AS SatFatGrams
  , COALESCE( SUM(i.CholesterolMilligrams * rx.Quantity)/r.OutputQty , 0) AS CholesterolMilligrams
  , COALESCE( SUM(i.SodiumMilligrams * rx.Quantity)/r.OutputQty , 0) AS SodiumMilligrams
  , COALESCE( SUM(i.CarbGrams * rx.Quantity)/r.OutputQty , 0) AS CarbGrams
  , COALESCE( SUM(i.FiberGrams * rx.Quantity)/r.OutputQty , 0) AS FiberGrams
  , COALESCE( SUM(i.SugarGrams * rx.Quantity)/r.OutputQty , 0) AS SugarGrams
  , COALESCE( SUM(i.ProteinGrams * rx.Quantity)/r.OutputQty , 0) AS ProteinGrams

 FROM Recipes r
 LEFT JOIN recipe_ingredients_expanded rx on rx.recipe_id=r.Id
 LEFT JOIN ingredients i ON rx.ingredient_id = i.id
 GROUP BY r.Id,r.OutputQty;

-- Join recipe data back to the result from view above
DROP VIEW IF EXISTS RecipesWithNutrition;
CREATE VIEW RecipesWithNutrition 
AS SELECT r.Name, r.Unit, r.OutputQty, rtv.* FROM Recipes r LEFT JOIN RecipeTotalValues rtv ON r.id=rtv.Id;

DROP VIEW IF EXISTS RecipeDetails;
CREATE VIEW RecipeDetails
AS SELECT Id
 , Name
 , Unit
 , OutputQty
 , CAST(Weight AS Int) AS Weight
 , '$' + CAST(ROUND(Cost, 2) AS Varchar) AS Cost
 , CAST(Calories AS Int) AS Calories
 , CAST(TTLFatGrams AS Int) AS TTLFatGrams
 , CAST(SatFatGrams AS Int) AS SatFatGrams
 , CAST(CholesterolMilligrams AS Int) AS CholesterolMilligrams
 , CAST(SodiumMilligrams AS Int) AS SodiumMilligrams
 , CAST(CarbGrams AS Int) AS CarbGrams
 , CAST(FiberGrams AS Int) AS FiberGrams
 , CAST(SugarGrams AS Int) AS SugarGrams
 , CAST(ProteinGrams AS Int) AS ProteinGrams
FROM RecipesWithNutrition;

-- Aggregate allergens up to recipes by walking the expanded ingredient tree.
-- Allergens a recipe contains: facility-only flags and diet markers are left out.
DROP VIEW IF EXISTS RecipeAllergens;
CREATE VIEW RecipeAllergens AS
SELECT DISTINCT rx.recipe_id, ia.allergen_id, a.name
FROM recipe_ingredients_expanded rx
JOIN ingredient_allergens ia ON rx.ingredient_id = ia.ingredient_id AND COALESCE(ia.facility, 0) = 0
JOIN allergens a ON ia.allergen_id = a.id AND COALESCE(a.kind, 'allergen') = 'allergen';

-- "Made in a facility that also handles": allergens some ingredient in
-- the tree is flagged facility for, and nothing in the tree contains.
DROP VIEW IF EXISTS RecipeFacilityAllergens;
CREATE VIEW RecipeFacilityAllergens AS
SELECT DISTINCT rx.recipe_id, ia.allergen_id, a.name
FROM recipe_ingredients_expanded rx
JOIN ingredient_allergens ia ON rx.ingredient_id = ia.ingredient_id AND ia.facility = 1
JOIN allergens a ON ia.allergen_id = a.id AND COALESCE(a.kind, 'allergen') = 'allergen'
WHERE NOT EXISTS (SELECT 1 FROM RecipeAllergens ra
                  WHERE ra.recipe_id = rx.recipe_id AND ra.allergen_id = ia.allergen_id);

-- Diet markers (Honey, Gelatin…) in a recipe's tree: read by diet rules
-- only, never shown as allergens.
DROP VIEW IF EXISTS RecipeMarkers;
CREATE VIEW RecipeMarkers AS
SELECT DISTINCT rx.recipe_id, ia.allergen_id, a.name
FROM recipe_ingredients_expanded rx
JOIN ingredient_allergens ia ON rx.ingredient_id = ia.ingredient_id
JOIN allergens a ON ia.allergen_id = a.id AND a.kind = 'marker';